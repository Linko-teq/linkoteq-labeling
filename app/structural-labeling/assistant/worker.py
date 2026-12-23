"""Private worker that turns uploaded PDF pages into editable draft proposals."""

from __future__ import annotations

import base64
import hashlib
import argparse
from io import BytesIO
import logging
import os
from pathlib import Path
import tempfile
import time
from urllib.parse import quote

import httpx
from PIL import Image

from linkoteq.analyze import analyze
from linkoteq.geometry import Box, Proposal, suppress_duplicates
from phase2_adapter import evaluate_phase2


LOG = logging.getLogger("structural-labeling-assistant")
VERSION = "linkoteq-auto-assistant-v4-phase2"
VISION_VERSION = "moondream3.1-cloudflare-tiles-v2"
VISION_MODEL = "@cf/moondream/moondream3.1-9B-A2B"
BUCKET = "structural-labeling-sources"
MAX_PDF_BYTES = 50 * 1024 * 1024
MAX_ANNOTATIONS = 1500


def env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"Required environment variable is missing: {name}")
    return value


SUPABASE_URL = os.environ.get("SUPABASE_URL", "").rstrip("/")
SERVICE_ROLE_KEY = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "")
POLL_SECONDS = max(1, min(int(os.environ.get("POLL_SECONDS", "4")), 60))


def headers() -> dict[str, str]:
    return {
        "apikey": SERVICE_ROLE_KEY,
        "Authorization": f"Bearer {SERVICE_ROLE_KEY}",
        "Content-Type": "application/json",
    }


def rpc(client: httpx.Client, name: str, payload: dict) -> object:
    response = client.post(f"{SUPABASE_URL}/rest/v1/rpc/{name}", headers=headers(), json=payload)
    response.raise_for_status()
    return response.json()


def candidate_scope(client: httpx.Client, candidate_id: str) -> dict[str, str]:
    response = client.get(
        f"{SUPABASE_URL}/rest/v1/structural_labeling_candidates",
        headers=headers(),
        params={"id": f"eq.{candidate_id}", "select": "project_group_id,source_id"},
    )
    response.raise_for_status()
    rows = response.json()
    if not isinstance(rows, list) or len(rows) != 1:
        raise ValueError("assistant_candidate_scope_unavailable")
    project_group_id = str(rows[0].get("project_group_id") or "").strip()
    source_id = str(rows[0].get("source_id") or "").strip()
    if not project_group_id or not source_id:
        raise ValueError("assistant_candidate_scope_invalid")
    return {"project_group_id": project_group_id, "source_id": source_id}


def download_source(
    client: httpx.Client, storage_path: str, expected_sha256: str, destination: Path
) -> None:
    encoded = quote(storage_path, safe="/")
    url = f"{SUPABASE_URL}/storage/v1/object/authenticated/{BUCKET}/{encoded}"
    digest = hashlib.sha256()
    size = 0
    with client.stream("GET", url, headers=headers()) as response:
        response.raise_for_status()
        with destination.open("wb") as output:
            for chunk in response.iter_bytes(1024 * 1024):
                size += len(chunk)
                if size > MAX_PDF_BYTES:
                    raise ValueError("source_pdf_exceeds_worker_limit")
                digest.update(chunk)
                output.write(chunk)
    if digest.hexdigest() != expected_sha256:
        raise ValueError("source_sha256_mismatch")


def convert_proposals(page, transform: dict, phase2: dict[str, object]) -> list[dict]:
    width = float(transform["effective_page_width_pt"])
    height = float(transform["effective_page_height_pt"])
    tolerance = 0.75
    if abs(page.width - width) > tolerance or abs(page.height - height) > tolerance:
        raise ValueError("assistant_page_geometry_does_not_match_source_transform")
    if int(page.rotation) % 360 != int(transform["page_rotation_deg"]) % 360:
        raise ValueError("assistant_page_rotation_does_not_match_source_transform")

    annotations: list[dict] = []
    for proposal in page.proposals[:MAX_ANNOTATIONS]:
        if proposal.label not in {"column", "beam", "wall"}:
            continue
        corners = proposal.box.corners()
        xmin = min(point[0] for point in corners)
        ymin = min(point[1] for point in corners)
        xmax = max(point[0] for point in corners)
        ymax = max(point[1] for point in corners)
        if xmin < 0 or ymin < 0 or xmax > width or ymax > height or xmin >= xmax or ymin >= ymax:
            continue
        annotations.append({
            "annotation_id": proposal.id,
            "class": proposal.label,
            "bbox": {"xmin": xmin, "ymin": ymin, "xmax": xmax, "ymax": ymax},
            "annotation_spec_version": "v0.2",
            "flags": {
                "source": "automatic-assistant",
                "confidence": round(float(proposal.score), 4),
                "evidence": str(proposal.evidence)[:240],
                "member": str(proposal.member)[:120],
                "review_required": True,
                "phase2_status": str(phase2["status"]),
                "phase2_ocr_route": str(phase2["ocr_route"]),
                "phase2_ocr_coverage": str(phase2["ocr_coverage"]),
                "phase2_evidence_count": int(phase2["evidence_count"]),
                "phase2_engine_commit": str(phase2["engine_commit"]),
            },
        })
    return annotations


def cloud_vision_proposals(client: httpx.Client, page) -> list[Proposal]:
    """Use Cloudflare's free Workers AI allocation for a visual detection pass."""
    account_id = os.environ.get("CLOUDFLARE_ACCOUNT_ID", "").strip()
    api_token = os.environ.get("CLOUDFLARE_API_TOKEN", "").strip()
    if not account_id and not api_token:
        return []
    if not account_id or not api_token:
        raise RuntimeError("Both CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN are required for visual detection")

    image = page.image.copy()
    image_width, image_height = image.size
    # A structural plan shrunk to one full-page image hides small column marks
    # and beam outlines. Two overlapping crops per axis retain local detail
    # while keeping the inference count bounded to 12 requests per page.
    tile_windows = []
    for y0, y1 in ((0.0, 0.58), (0.42, 1.0)):
        for x0, x1 in ((0.0, 0.58), (0.42, 1.0)):
            tile_windows.append((
                round(x0 * image_width), round(y0 * image_height),
                round(x1 * image_width), round(y1 * image_height),
            ))
    endpoint = f"https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/run/{VISION_MODEL}"
    headers = {"Authorization": f"Bearer {api_token}", "Content-Type": "application/json"}
    categories = {
        "column": "a structural column footprint or column symbol, usually a small square or rectangle, on a structural foundation or framing plan; exclude text and unrelated grid intersections",
        "beam": "a drawn structural beam or girder member, shown as a long narrow rectangle between supports on a structural framing plan; exclude dimension lines and text",
        "wall": "a structural shear wall or bearing wall segment, shown as a thick continuous wall on a structural plan; exclude thin dimension lines",
    }
    proposals: list[Proposal] = []
    for tile_index, (left, top, right, bottom) in enumerate(tile_windows, start=1):
        tile = image.crop((left, top, right, bottom))
        tile.thumbnail((1800, 1800), Image.Resampling.LANCZOS)
        buffer = BytesIO()
        tile.save(buffer, format="JPEG", quality=82, optimize=True)
        image_data = "data:image/jpeg;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")
        for label, target in categories.items():
            response = client.post(endpoint, headers=headers, json={
                "task": "detect", "image": image_data, "target": target, "max_objects": 150,
            })
            response.raise_for_status()
            payload = response.json()
            if payload.get("success") is False:
                raise RuntimeError(f"Cloudflare vision request failed: {str(payload.get('errors', 'unknown error'))[:240]}")
            if "result" in payload:
                result = payload["result"]
            elif "data" in payload:
                result = payload["data"]
            else:
                result = {}
            objects = result if isinstance(result, list) else result.get("objects", []) if isinstance(result, dict) else []
            LOG.info(
                "Cloudflare detection tile=%d label=%s result_type=%s objects=%d",
                tile_index, label, type(result).__name__, len(objects) if isinstance(objects, list) else -1,
            )
            accepted = 0
            for item in objects[:150]:
                if not isinstance(item, dict):
                    continue
                box = item.get("box") if isinstance(item.get("box"), dict) else item
                try:
                    x0 = float(box.get("x_min", box.get("xmin")))
                    y0 = float(box.get("y_min", box.get("ymin")))
                    x1 = float(box.get("x_max", box.get("xmax")))
                    y1 = float(box.get("y_max", box.get("ymax")))
                    score = float(item.get("score", 0.5))
                except (TypeError, ValueError):
                    continue
                if max(abs(x0), abs(y0), abs(x1), abs(y1)) > 1.0001:
                    continue
                pixel_x0 = left + min(x0, x1) * (right-left)
                pixel_x1 = left + max(x0, x1) * (right-left)
                pixel_y0 = top + min(y0, y1) * (bottom-top)
                pixel_y1 = top + max(y0, y1) * (bottom-top)
                page_x0, page_x1 = pixel_x0*page.width/image_width, pixel_x1*page.width/image_width
                page_y0, page_y1 = pixel_y0*page.height/image_height, pixel_y1*page.height/image_height
                if (page_x0 < 0 or page_y0 < 0 or page_x1 > page.width or page_y1 > page.height or
                        page_x1-page_x0 < 0.5 or page_y1-page_y0 < 0.5):
                    continue
                proposals.append(Proposal(
                    label=label,
                    box=Box.corners_box(page_x0, page_y0, page_x1, page_y1),
                    score=max(0.0, min(score, 0.75)),
                    evidence=f"Cloudflare Moondream tiled detection: {target}",
                    member=label.title(),
                ))
                accepted += 1
            LOG.info("Cloudflare detections accepted tile=%d label=%s count=%d", tile_index, label, accepted)
    return proposals


def process_job(client: httpx.Client, job: dict) -> None:
    job_id = job["id"]
    candidate_id = job["candidate_id"]
    try:
        if job.get("mime_type") != "application/pdf":
            raise ValueError("automatic_assistant_accepts_pdf_sources_only")
        page_index = int(job["page_index"])
        transform = job["transform_metadata"]
        if page_index < 0 or page_index > 199:
            raise ValueError("page_index_out_of_supported_range")
        scope = candidate_scope(client, candidate_id)
        with tempfile.TemporaryDirectory(prefix="linkoteq-label-") as temp:
            source = Path(temp) / "source.pdf"
            download_source(client, job["storage_path"], job["source_sha256"], source)
            result = next(analyze(source, pages=[page_index + 1]), None)
            if result is None or result.sha256 != job["source_sha256"]:
                raise ValueError("assistant_page_analysis_failed")
            visual = cloud_vision_proposals(client, result)
            if visual:
                result.proposals = suppress_duplicates([*result.proposals, *visual])
            phase2 = evaluate_phase2(
                result,
                transform=transform,
                project_group_id=scope["project_group_id"],
                source_id=scope["source_id"],
                page_index=page_index,
            )
            annotations = convert_proposals(result, transform, phase2)
        rpc(client, "labeling_finish_auto_label_job", {
            "p_job_id": job_id,
            "p_annotations": annotations,
            "p_worker_version": f"{VERSION}+{VISION_VERSION if visual else 'heuristics-only'}",
            "p_error": None,
        })
        LOG.info("Processed candidate %s page %d (%d proposals)", candidate_id, page_index + 1, len(annotations))
    except Exception as error:  # The failure detail is stored for owner diagnostics.
        detail = f"{type(error).__name__}: {error}"[:500]
        try:
            rpc(client, "labeling_finish_auto_label_job", {
                "p_job_id": job_id,
                "p_annotations": [],
                "p_worker_version": VERSION,
                "p_error": detail,
            })
        except Exception:
            LOG.exception("Could not record failure for auto-label job %s", job_id)
        LOG.warning("Auto-label job %s failed: %s", job_id, detail)


def claim_and_process(client: httpx.Client) -> bool:
    job = rpc(client, "labeling_claim_auto_label_job", {})
    if not isinstance(job, dict) or not job.get("id"):
        return False
    process_job(client, job)
    return True


def main() -> None:
    global SUPABASE_URL, SERVICE_ROLE_KEY
    parser = argparse.ArgumentParser(description="Process automatic structural-labeling jobs.")
    parser.add_argument(
        "--drain",
        action="store_true",
        help="Process queued jobs until the queue is empty, then exit.",
    )
    parser.add_argument(
        "--max-jobs",
        type=int,
        default=40,
        help="Maximum jobs to claim in drain mode (default: 40).",
    )
    args = parser.parse_args()
    if args.max_jobs < 1:
        parser.error("--max-jobs must be greater than zero")

    SUPABASE_URL = env("SUPABASE_URL").rstrip("/")
    SERVICE_ROLE_KEY = env("SUPABASE_SERVICE_ROLE_KEY")
    timeout = httpx.Timeout(connect=15, read=90, write=30, pool=15)
    with httpx.Client(timeout=timeout, follow_redirects=False) as client:
        LOG.info("Automatic assistant worker started (%s)", VERSION)
        if args.drain:
            processed = 0
            while processed < args.max_jobs:
                if not claim_and_process(client):
                    break
                processed += 1
            LOG.info("Drain complete (%d jobs processed)", processed)
            return

        while True:
            try:
                if claim_and_process(client):
                    continue
            except Exception:
                LOG.exception("Auto-label queue poll failed")
            time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))
    main()
