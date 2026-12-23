import { NextRequest, NextResponse } from "next/server";
import { requireAuthenticatedUser } from "../../../../../../lib/structural-labeling/server";
import { dispatchAutomaticAssistantWorker } from "../../../../../../lib/structural-labeling/auto-assistant-dispatch";

export async function GET(request: NextRequest, context: { params: Promise<{ id: string }> }) {
  try {
    const { id } = await context.params;
    const { supabase } = await requireAuthenticatedUser(request.headers.get("authorization"));
    const { data, error } = await supabase.rpc("labeling_get_auto_label_job_status", {
      p_candidate_id: id,
    });
    if (error) throw new Error(error.message);
    return NextResponse.json(data ?? { status: "not_queued" });
  } catch (error) {
    const message = error instanceof Error ? error.message : "assistant_status_failed";
    const status = message.includes("authentication_required") ? 401 : 403;
    return NextResponse.json({ error: message }, { status });
  }
}

export async function POST(request: NextRequest, context: { params: Promise<{ id: string }> }) {
  try {
    const { id } = await context.params;
    const { supabase } = await requireAuthenticatedUser(request.headers.get("authorization"));
    const { data, error } = await supabase.rpc("labeling_enqueue_auto_label_candidate", {
      p_candidate_id: id,
    });
    if (error) throw new Error(error.message);
    const status = typeof data?.status === "string" ? data.status : "pending";
    const autoLabelWorkerTriggered = status === "pending" ? await dispatchAutomaticAssistantWorker() : false;
    return NextResponse.json({ status, autoLabelWorkerTriggered, candidateId: id });
  } catch (error) {
    const message = error instanceof Error ? error.message : "assistant_queue_failed";
    const status = message.includes("authentication_required") ? 401
      : message.includes("permission") ? 403
      : message.includes("required") || message.includes("available") || message.includes("already_has_labels") ? 409
      : 500;
    return NextResponse.json({ error: message }, { status });
  }
}
