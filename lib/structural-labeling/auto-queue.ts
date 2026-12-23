import type { SupabaseClient } from "@supabase/supabase-js";

export async function enqueueAutomaticLabeling(
  supabase: SupabaseClient,
  mimeType: string,
  candidateIds: string[],
): Promise<{ queued: number; available: boolean }> {
  if (mimeType !== "application/pdf" || candidateIds.length === 0) {
    return { queued: 0, available: true };
  }
  const { data, error } = await supabase.rpc("labeling_enqueue_auto_label_jobs", {
    p_candidate_ids: candidateIds,
  });
  if (error || !Number.isInteger(data)) return { queued: 0, available: false };
  return { queued: data as number, available: true };
}
