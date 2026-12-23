import { NextRequest, NextResponse } from "next/server";
import { requireAuthenticatedUser } from "../../../../lib/structural-labeling/server";

export async function GET(request: NextRequest) {
  try {
    const { supabase, user } = await requireAuthenticatedUser(
      request.headers.get("authorization"),
    );

    const [
      { data: permissions, error: permissionError },
      { data: candidates, error: candidateError },
    ] = await Promise.all([
      supabase
        .from("structural_labeling_permissions")
        .select("permission")
        .eq("user_id", user.id),
      (request.nextUrl.searchParams.get("includeApproved") === "1"
        ? supabase.from("structural_labeling_candidates").select("*").is("deleted_at", null)
        : supabase.from("structural_labeling_candidates").select("*").is("deleted_at", null).neq("workflow_state", "owner-approved")
      ).order("created_at", { ascending: true }),
    ]);

    if (permissionError) throw new Error(permissionError.message);
    if (candidateError) throw new Error(candidateError.message);

    const permissionList = (permissions ?? []).map((row) => row.permission);

    if (permissionList.length === 0) {
      const { error: requestError } = await supabase.rpc(
        "platform_request_employee_access",
      );

      if (requestError) {
        throw new Error(requestError.message);
      }
    }

    const metadata = user.app_metadata ?? {};
    const baseRole =
      typeof metadata.role === "string"
        ? metadata.role
        : typeof metadata.user_type === "string"
          ? metadata.user_type
          : null;

    // Owner-only operational overview. No service-role key or new write privilege.
    // The recorded start actor and last draft author are evidence, not a live editing lock.
    const canMonitor = (baseRole === "owner" || baseRole === "admin")
      && permissionList.includes("labeling.workspace")
      && permissionList.includes("labeling.owner_review");
    let activityError: string | null = null;
    let activity: Record<string, {
      uploadedBy: string | null;
      startedBy: string | null;
      startedAt: string | null;
      lastSavedBy: string | null;
      lastSavedAt: string | null;
      revisionNo: number | null;
    }> = {};
    if (canMonitor && request.nextUrl.searchParams.get("includeActivity") === "1") {
      try {
        const all = candidates ?? [];
        const active = all.filter(c => !["candidate","suitable-for-labeling","unsuitable-for-labeling"].includes(c.workflow_state));
        if (all.length) {
          const directory = await supabase.rpc("labeling_list_employee_permissions");
          if (directory.error) throw new Error(directory.error.message);
          const names = new Map<string, string>((directory.data ?? []).map((e: {user_id: string; email: string | null}) => [e.user_id, e.email || e.user_id]));
          // Display names are informational only. The existing profiles RLS governs access.
          const profileIds = [...new Set([...names.keys(), ...all.map(c => c.created_by).filter((id): id is string => typeof id === "string")])];
          for (let i = 0; i < profileIds.length; i += 100) {
            const profiles = await supabase.from("profiles").select("id,full_name").in("id", profileIds.slice(i, i + 100));
            if (!profiles.error) for (const p of profiles.data ?? []) {
              if (typeof p.full_name === "string" && p.full_name.trim()) names.set(p.id, p.full_name.trim());
            }
          }
          const name = (id: string | null | undefined) => id ? names.get(id) ?? `Employee ID: ${id}` : null;
          for (const c of all) activity[c.id] = { uploadedBy: name(c.created_by), startedBy: null, startedAt: null, lastSavedBy: null, lastSavedAt: null, revisionNo: null };
          // Bound concurrent lookups. Fetch only event and revision metadata; never annotation payloads.
          for (let i = 0; i < active.length; i += 8) {
            const batch = await Promise.all(active.slice(i, i + 8).map(async c => {
              const [start, draft] = await Promise.all([
                supabase.from("structural_labeling_audit_events")
                  .select("actor_id,created_at").eq("candidate_id", c.id)
                  .eq("actor_role", "employee").eq("new_state", "labeling-in-progress")
                  .in("prior_state", ["suitable-for-labeling", "revision-required"])
                  .order("created_at", {ascending: false}).limit(1).maybeSingle(),
                supabase.from("structural_labeling_annotation_revisions")
                  .select("created_by,created_at,revision_no").eq("candidate_id", c.id)
                  .in("revision_kind", ["employee-draft", "employee-submission"])
                  .order("revision_no", {ascending: false}).limit(1).maybeSingle(),
              ]);
              if (start.error || draft.error) throw new Error("Activity metadata could not be loaded");
              // A previous cycle's saved draft must not be presented as a current-cycle save.
              const recent = draft.data && (!start.data || Date.parse(draft.data.created_at) >= Date.parse(start.data.created_at)) ? draft.data : null;
              return [c.id, {
                uploadedBy: name(c.created_by),
                startedBy: name(start.data?.actor_id),
                startedAt: start.data?.created_at ?? null,
                lastSavedBy: name(recent?.created_by),
                lastSavedAt: recent?.created_at ?? null,
                revisionNo: recent?.revision_no ?? null,
              }] as const;
            }));
            for (const [id, row] of batch) activity[id] = row;
          }
        }
      } catch {
        activity = {};
        activityError = "Employee activity could not be loaded. Refresh to retry.";
      }
    }
    return NextResponse.json({
      baseRole,
      permissions: permissionList,
      candidates: candidates ?? [],
      ...(canMonitor ? { activity, activityError } : {}),
    }, { headers: { "Cache-Control": "private, no-store" } });
  } catch (error) {
    const message = error instanceof Error ? error.message : "request_failed";
    return NextResponse.json({ error: message }, { status: message.includes("authentication_required") ? 401 : 403 });
  }
}
