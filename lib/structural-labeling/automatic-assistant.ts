import { randomUUID } from "node:crypto";
import type { Annotation, TransformMetadata } from "./contract";

type PointBox = { x: number; y: number; width: number; height: number; rotation?: number };
type OutputProposal = {
  id?: string;
  label: string;
  box: PointBox;
  score?: number;
  evidence?: string;
  member?: string;
};

export type AssistantOutput = {
  sourceSha256: string;
  page: number;
  displayWidthPt: number;
  displayHeightPt: number;
  pdfRotation: number;
  proposals: OutputProposal[];
};

function isObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function finite(value: unknown): value is number {
  return typeof value === "number" && Number.isFinite(value);
}

export function parseAssistantOutput(value: unknown): AssistantOutput {
  if (!isObject(value)) throw new Error("invalid_assistant_output");
  if (
    typeof value.sourceSha256 !== "string" ||
    !/^[0-9a-f]{64}$/i.test(value.sourceSha256) ||
    !Number.isInteger(value.page) || (value.page as number) < 1 ||
    !finite(value.displayWidthPt) || value.displayWidthPt <= 0 ||
    !finite(value.displayHeightPt) || value.displayHeightPt <= 0 ||
    !finite(value.pdfRotation) || ![0, 90, 180, 270].includes(((value.pdfRotation % 360) + 360) % 360) ||
    !Array.isArray(value.proposals) || value.proposals.length < 1 || value.proposals.length > 1500
  ) {
    throw new Error("invalid_assistant_output_metadata");
  }
  return value as unknown as AssistantOutput;
}

export function assistantOutputAnnotations(
  proposals: OutputProposal[],
  transform: TransformMetadata,
): Annotation[] {
  const width = transform.effective_page_width_pt;
  const height = transform.effective_page_height_pt;
  return proposals.map((proposal) => {
    if (!isObject(proposal) || !["column", "beam", "wall"].includes(proposal.label)) {
      throw new Error("invalid_assistant_proposal_class");
    }
    const box = proposal.box;
    if (
      !isObject(box) || !finite(box.x) || !finite(box.y) ||
      !finite(box.width) || !finite(box.height) ||
      box.width <= 0 || box.height <= 0 ||
      (box.rotation !== undefined && !finite(box.rotation))
    ) {
      throw new Error("invalid_assistant_proposal_box");
    }
    const angle = (((box.rotation ?? 0) % 360) + 360) % 360 * Math.PI / 180;
    const cos = Math.cos(angle), sin = Math.sin(angle);
    const cx = box.x + box.width / 2, cy = box.y + box.height / 2;
    const corners = [
      [-box.width / 2, -box.height / 2], [box.width / 2, -box.height / 2],
      [box.width / 2, box.height / 2], [-box.width / 2, box.height / 2],
    ].map(([x, y]) => ({ x: cx + cos * x - sin * y, y: cy + sin * x + cos * y }));
    const bbox = {
      xmin: Math.min(...corners.map((point) => point.x)),
      ymin: Math.min(...corners.map((point) => point.y)),
      xmax: Math.max(...corners.map((point) => point.x)),
      ymax: Math.max(...corners.map((point) => point.y)),
    };
    if (bbox.xmin < 0 || bbox.ymin < 0 || bbox.xmax > width || bbox.ymax > height) {
      throw new Error("assistant_proposal_outside_source_page");
    }
    const score = finite(proposal.score) ? proposal.score : 0;
    if (score < 0 || score > 1) throw new Error("invalid_assistant_confidence");
    const evidence = typeof proposal.evidence === "string" ? proposal.evidence.slice(0, 240) : "";
    const member = typeof proposal.member === "string" ? proposal.member.slice(0, 120) : "";
    return {
      annotation_id: typeof proposal.id === "string" && proposal.id.trim() ? proposal.id : randomUUID(),
      class: proposal.label as Annotation["class"],
      bbox,
      annotation_spec_version: "v0.2",
      flags: { source: "automatic-assistant", confidence: score, evidence, member, review_required: true },
    };
  });
}
