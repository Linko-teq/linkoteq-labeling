import { NextRequest, NextResponse } from "next/server";
import { requireAuthenticatedUser } from "../../../../../lib/structural-labeling/server";
import { assertAnnotationsValid } from "../../../../../lib/structural-labeling/validation";
import type { TransformMetadata } from "../../../../../lib/structural-labeling/contract";
import { assistantOutputAnnotations, parseAssistantOutput } from "../../../../../lib/structural-labeling/automatic-assistant";

const MAX_BODY_BYTES = 5 * 1024 * 1024;
const VERSION = "desktop-assistant-output-v1";

export async function POST(request: NextRequest) {
  try {
    const contentLength = Number(request.headers.get("content-length") ?? 0);
    if (contentLength > MAX_BODY_BYTES) {
      return NextResponse.json({ error: "assistant_output_too_large" }, { status: 413 });
    }
    const { supabase } = await requireAuthenticatedUser(request.headers.get("authorization"));
    const permissions = await supabase.rpc("platform_my_permissions");
    if (permissions.error) throw new Error(permissions.error.message);
    if (!(Array.isArray(permissions.data) && permissions.data.includes("labeling.annotate"))) {
      return NextResponse.json({ error: "labeling_annotate_permission_required" }, { status: 403 });
    }

    const rawBody = await request.text();
    if (new TextEncoder().encode(rawBody).byteLength > MAX_BODY_BYTES) {
      return NextResponse.json({ error: "assistant_output_too_large" }, { status: 413 });
    }
    let decoded: unknown;
    try {
      decoded = JSON.parse(rawBody);
    } catch {
      return NextResponse.json({ error: "invalid_assistant_output_json" }, { status: 400 });
    }
    const body = parseAssistantOutput(decoded);
    const sourceSha256 = body.sourceSha256.toLowerCase();
    const pageIndex = body.page - 1;
    const { data: candidate, error: candidateError } = await supabase
      .from("structural_labeling_candidates")
      .select("id,source_sha256,page_index,workflow_state,transform_metadata,original_filename")
      .eq("source_sha256", sourceSha256)
      .eq("page_index", pageIndex)
      .is("deleted_at", null)
      .in("workflow_state", ["candidate", "suitable-for-labeling", "labeling-in-progress"])
      .order("created_at", { ascending: false })
      .limit(1)
      .maybeSingle();
    if (candidateError) throw new Error(candidateError.message);
    if (!candidate) return NextResponse.json({ error: "matching_uploaded_candidate_not_found" }, { status: 404 });

    const transform = candidate.transform_metadata as TransformMetadata;
    if (
      Math.abs(transform.effective_page_width_pt - body.displayWidthPt) > 0.75 ||
      Math.abs(transform.effective_page_height_pt - body.displayHeightPt) > 0.75 ||
      transform.page_rotation_deg !== (((body.pdfRotation % 360) + 360) % 360)
    ) {
      return NextResponse.json({ error: "assistant_output_geometry_mismatch" }, { status: 422 });
    }
    const annotations = assistantOutputAnnotations(body.proposals, transform);
    assertAnnotationsValid(annotations, transform);
    const { data, error } = await supabase.rpc("labeling_import_auto_suggestion", {
      p_candidate_id: candidate.id,
      p_source_sha256: sourceSha256,
      p_annotations: annotations,
      p_assistant_version: VERSION,
    });
    if (error) throw new Error(error.message);
    return NextResponse.json({ state: data, candidateId: candidate.id, proposalCount: annotations.length, humanReviewRequired: true });
  } catch (error) {
    const message = error instanceof Error ? error.message : "assistant_output_import_failed";
    const status = message.includes("authentication_required") ? 401
      : message.includes("permission") ? 403
      : message.startsWith("invalid_") || message.startsWith("assistant_") ? 422
      : 500;
    return NextResponse.json({ error: message }, { status });
  }
}
