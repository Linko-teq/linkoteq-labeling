"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import UploadDrawing from "./UploadDrawing";
import AnnotationEditor from "./AnnotationEditor";
import Gpt7HandoffRecovery from "./Gpt7HandoffRecovery";
import StructuralLabelingPermissionAdmin from "./regionkit/StructuralLabelingPermissionAdmin";
import { labelingApi } from "./client";
import type { Annotation, TransformMetadata } from "../../lib/structural-labeling/contract";

type Candidate = {
  id: string;
  workflow_state: string;
  page_index: number | null;
  page_id: string | null;
  original_filename: string | null;
  source_ref: string;
  source_sha256: string;
  source_kind?: string;
  source_mime_type?: string | null;
  transform_metadata: unknown;
  duplicate_of: string | null;
  project_group_id?: string;
  created_at?: string;
  unsuitable_reason?: string | null;
  gpt7_exported_at?: string | null;
  gpt7_commit_sha?: string | null;
  gpt7_export_path?: string | null;
};

type Revision = {
  annotations: Annotation[];
  transform_metadata: TransformMetadata;
  revision_no: number;
  revision_kind: string;
  created_at?: string;
  created_by?: string;
};

type WorkActivity = {
  uploadedBy: string | null;
  startedBy: string | null;
  startedAt: string | null;
  lastSavedBy: string | null;
  lastSavedAt: string | null;
  revisionNo: number | null;
};

type Detail = {
  candidate: Candidate;
  revisions: Revision[];
  audit: Array<{ event_id?: string; actor_role?: string; actor_id?: string; new_state?: string; reason?: string | null; created_at?: string }>;
};

const DELETABLE_STATES = new Set([
  "candidate",
  "suitable-for-labeling",
  "unsuitable-for-labeling",
  "labeling-in-progress",
  "revision-required",
]);

const STATUS: Record<string, string> = {
  candidate: "Not started", "suitable-for-labeling": "Ready to label",
  "unsuitable-for-labeling": "Unsuitable", "labeling-in-progress": "In progress",
  "submitted-for-owner-qa": "Awaiting review", "owner-approved": "Approved",
  "owner-rejected": "Rejected", "revision-required": "Needs revision",
};
function handedOff(c: Candidate) { return Boolean(c.gpt7_exported_at && c.gpt7_commit_sha && c.gpt7_export_path); }
const FINAL = new Set(["owner-approved", "owner-rejected", "unsuitable-for-labeling"]);
function statusLabel(state?: string) { return state ? STATUS[state] ?? state : "Unknown"; }
function dateLabel(value?: string) { return value ? new Date(value).toLocaleString() : ""; }

function labelOf(candidate: Candidate) {
  return candidate.original_filename || candidate.page_id || candidate.id;
}

export default function StructuralLabelingWorkspace() {
  const [permissions, setPermissions] = useState<string[]>([]);
  const [baseRole, setBaseRole] = useState<string | null>(null);
  const [activity, setActivity] = useState<Record<string, WorkActivity>>({});
  const [activityError, setActivityError] = useState<string | null>(null);
  const [employeeFilter, setEmployeeFilter] = useState("");
  const initializedFilter = useRef(false);
  const [candidates, setCandidates] = useState<Candidate[]>([]);
  const [selected, setSelected] = useState<string | null>(null);
  const [multiSelected, setMultiSelected] = useState<Set<string>>(() => new Set());
  const [detail, setDetail] = useState<Detail | null>(null);
  const [message, setMessage] = useState("");
  const [actionMessage, setActionMessage] = useState("");
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [loading, setLoading] = useState(true);
  const [query, setQuery] = useState("");
  const [filter, setFilter] = useState("tasks");
  const [manage, setManage] = useState(false);
  const [viewRevision, setViewRevision] = useState<number | null>(null);
  const [dirty, setDirty] = useState(false);
  const [saving, setSaving] = useState(false);
  const [queueOpen, setQueueOpen] = useState(true);
  const detailRequest = useRef(0);
  const selectedRef = useRef<string | null>(null);
  const selectDrawing = (id: string | null) => {
    if (saving || busy || (id !== selected && dirty && !window.confirm("Discard unsaved label changes?"))) return;
    if (id !== selected) {
      selectedRef.current = id;
      setDetail(null); setViewRevision(null); setReason(""); setDirty(false);
      setActionMessage(""); setMessage(""); setSelected(id);
    }
    setQueueOpen(!id);
    const url = new URL(window.location.href);
    if (id) url.searchParams.set("candidate", id); else url.searchParams.delete("candidate");
    window.history.replaceState(null, "", url);
  };
  useEffect(() => {
    const warn = (event: BeforeUnloadEvent) => { if (dirty || saving) { event.preventDefault(); event.returnValue = ""; } };
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [dirty, saving]);

  const has = useCallback(
    (permission: string) => permissions.includes(permission),
    [permissions],
  );

  const refreshQueue = useCallback(async () => {
    const body = await labelingApi<{permissions: string[]; baseRole?: string | null; candidates: Candidate[]; activity?: Record<string, WorkActivity>; activityError?: string | null}>("/api/structural-labeling/candidates?includeApproved=1&includeActivity=1");
    setBaseRole(body.baseRole ?? null);
    setActivity(body.activity ?? {});
    setActivityError(body.activityError ?? null);
    if (!initializedFilter.current) {
      initializedFilter.current = true;
      if ((body.baseRole === "owner" || body.baseRole === "admin") && body.permissions.includes("labeling.owner_review")) setFilter("owner-active");
    }
    const next = (body.candidates ?? []) as Candidate[];
    setPermissions(body.permissions ?? []);
    setCandidates(next);
    setLoading(false);
    if (selectedRef.current && !next.some(item => item.id === selectedRef.current)) {
      selectedRef.current = null; setSelected(null); setDetail(null); setQueueOpen(true); setViewRevision(null); setDirty(false);
    }
    setMultiSelected((current) => {
      const ids = new Set(next.map((item) => item.id));
      return new Set([...current].filter((id) => ids.has(id)));
    });
  }, []);

  const refreshDetail = useCallback(async (id: string) => {
    const seq = ++detailRequest.current;
    const result = await labelingApi<Detail>(`/api/structural-labeling/candidates/${id}`);
    if (seq === detailRequest.current && selectedRef.current === id) setDetail(result);
  }, []);

  useEffect(() => {
    const id = new URLSearchParams(window.location.search).get("candidate");
    if (id) { selectedRef.current = id; setSelected(id); setQueueOpen(false); }
    void refreshQueue().catch((error) => { setMessage(error.message); setLoading(false); });
  }, [refreshQueue]);

  useEffect(() => {
    if (selected) {
      void refreshDetail(selected).catch((error) => setMessage(error.message));
    } else {
      setDetail(null);
    }
  }, [selected, refreshDetail]);

  const selectedCandidate = useMemo(
    () => candidates.find((candidate) => candidate.id === selected) ?? null,
    [candidates, selected],
  );

  const state = detail?.candidate.id === selected ? detail.candidate.workflow_state : selectedCandidate?.workflow_state;
  const employeeCanAnnotate = baseRole === "employee" && has("labeling.annotate");
  const ownerCanReview = has("labeling.owner_review");
  const ownerMonitor = (baseRole === "owner" || baseRole === "admin") && ownerCanReview;
  const activeCount = candidates.filter(c => c.workflow_state === "labeling-in-progress").length;
  const notStartedCount = candidates.filter(c => ["candidate", "suitable-for-labeling"].includes(c.workflow_state)).length;
  const sentCount = candidates.filter(handedOff).length;
  const waitingCount = candidates.filter(c => c.workflow_state === "submitted-for-owner-qa").length;
  const correctionCount = candidates.filter(c => c.workflow_state === "revision-required").length;
  const employeeNames = [...new Set(Object.values(activity).flatMap(a => [a.uploadedBy, a.startedBy, a.lastSavedBy]).filter((v): v is string => Boolean(v)))].sort();
  const canEdit =
    (state === "labeling-in-progress" && employeeCanAnnotate) ||
    (state === "submitted-for-owner-qa" && ownerCanReview);

  const activeDetail = detail?.candidate.id === selected ? detail : null;
  const latestRevision = activeDetail?.revisions.at(-1) ?? null;
  const historical = viewRevision !== null;
  const shownRevisions = historical ? (activeDetail?.revisions ?? []).filter((r) => r.revision_no <= viewRevision!) : activeDetail?.revisions ?? [];
  const reviewEvent = [...(activeDetail?.audit ?? [])].reverse().find((e) => e.new_state === "revision-required" || e.new_state === "owner-rejected");
  const needsAction = (c: Candidate) =>
    (ownerCanReview && c.workflow_state === "submitted-for-owner-qa") ||
    (employeeCanAnnotate && ["candidate", "suitable-for-labeling", "labeling-in-progress", "revision-required"].includes(c.workflow_state)) ||
    (has("labeling.submit") && c.workflow_state === "labeling-in-progress");
  const visibleCandidates = candidates.filter((c) => {
    const matches = filter === "all" || (filter === "gpt7-sent" ? handedOff(c) : filter === "not-started" ? ["candidate", "suitable-for-labeling"].includes(c.workflow_state) : filter === "owner-active" ? ["labeling-in-progress", "submitted-for-owner-qa", "revision-required"].includes(c.workflow_state) : filter === "tasks" ? needsAction(c) : filter === "archive" ? FINAL.has(c.workflow_state) : c.workflow_state === filter);
    const work = activity[c.id];
    const byEmployee = !ownerMonitor || !employeeFilter || work?.uploadedBy === employeeFilter || work?.startedBy === employeeFilter || work?.lastSavedBy === employeeFilter;
    return matches && byEmployee && [labelOf(c), c.project_group_id, c.page_id, ...(ownerMonitor ? [work?.uploadedBy, work?.startedBy, work?.lastSavedBy] : [])].some((v) => v?.toLowerCase().includes(query.trim().toLowerCase()));
  });
  function recall(rev: number | null) {
    if (rev === viewRevision || saving || busy || (dirty && !window.confirm("Discard unsaved label changes to view a revision?"))) return;
    setDirty(false); setViewRevision(rev); setReason("");
  }
  const savedLabelCount = latestRevision?.revision_kind === "automatic-suggestion"
    ? 0
    : latestRevision?.annotations?.length ?? 0;

  const canRemove = useCallback(
    (candidate: Candidate) =>
      has("labeling.upload") && DELETABLE_STATES.has(candidate.workflow_state),
    [has],
  );

  const removableCandidates = useMemo(
    () => candidates.filter(canRemove),
    [candidates, canRemove],
  );

  const selectedRemovable = useMemo(
    () => candidates.filter((candidate) => multiSelected.has(candidate.id) && canRemove(candidate)),
    [candidates, multiSelected, canRemove],
  );

  async function action(name: string, actionReason?: string) {
    if (!selected || !activeDetail || historical || saving || dirty) return;
    setBusy(true);
    setActionMessage(`Running: ${name}...`);
    try {
      await labelingApi("/api/structural-labeling/action", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          candidateId: selected,
          action: name,
          reason: actionReason || null,
        }),
      });
      setReason("");
      setActionMessage(`Action complete: ${name}`);
      await Promise.all([refreshQueue(), refreshDetail(selected)]);
    } catch (error) {
      const text = error instanceof Error ? error.message : "Action failed";
      setMessage(text);
      setActionMessage(`Failed: ${text}`);
    } finally {
      setBusy(false);
    }
  }

  async function runAutomaticFirstPass() {
    if (!selected || !activeDetail || busy || saving || dirty || historical) return;
    setBusy(true);
    setActionMessage("Queueing automatic first pass...");
    try {
      const result = await labelingApi<{ status: string; autoLabelWorkerTriggered: boolean }>(
        `/api/structural-labeling/candidates/${selected}/assistant`,
        { method: "POST" },
      );
      if (result.status === "pending" || result.status === "processing") {
        setActionMessage(result.autoLabelWorkerTriggered
          ? "Automatic first pass is running. Waiting for the worker’s result…"
          : "Automatic first pass is queued. Waiting for the worker’s result…");
        const terminal = new Set(["completed", "no_proposals", "failed", "superseded"]);
        let finalStatus = result.status;
        for (let attempt = 0; attempt < 36 && !terminal.has(finalStatus); attempt += 1) {
          await new Promise((resolve) => window.setTimeout(resolve, 5000));
          const status = await labelingApi<{ status?: string }>(
            `/api/structural-labeling/candidates/${selected}/assistant`,
          );
          finalStatus = status.status ?? "pending";
        }
        await Promise.all([refreshQueue(), refreshDetail(selected)]);
        setActionMessage(finalStatus === "completed"
          ? "Automatic suggestions are ready. Review every box before saving."
          : finalStatus === "no_proposals"
            ? "The automatic pass finished but found no suggestions for this drawing. Please label it manually; the screen’s count is zero because no boxes were generated."
            : terminal.has(finalStatus)
              ? `Automatic first pass ended: ${finalStatus.replaceAll("_", " ")}. Refresh and try manual labeling if no boxes are shown.`
              : "The worker is still processing. Use Refresh in a moment to check for suggestions.");
      } else {
        setActionMessage(`Automatic first pass is ${result.status.replaceAll("_", " ")}.`);
        await Promise.all([refreshQueue(), refreshDetail(selected)]);
      }
    } catch (error) {
      const text = error instanceof Error ? error.message : "Could not queue automatic labeling.";
      setMessage(text);
      setActionMessage(`Automatic first pass could not start: ${text}`);
    } finally {
      setBusy(false);
    }
  }

  async function removeOne() {
    if (!selected || !selectedCandidate || !canRemove(selectedCandidate) || saving || dirty) return;
    if (!window.confirm(`Remove "${labelOf(selectedCandidate)}" from the active labeling queue? Source and audit history will be preserved.`)) return;

    setBusy(true);
    try {
      await labelingApi(`/api/structural-labeling/candidates/${selected}/delete`, { method: "DELETE" });
      setMultiSelected((current) => {
        const next = new Set(current);
        next.delete(selected);
        return next;
      });
      selectedRef.current = null;
      setSelected(null);
      setDetail(null);
      setQueueOpen(true);
      setActionMessage("Drawing removed from the active labeling queue.");
      await refreshQueue();
    } catch (error) {
      const text = error instanceof Error ? error.message : "Delete failed";
      setMessage(text);
      setActionMessage(`Failed: ${text}`);
    } finally {
      setBusy(false);
    }
  }

  function toggleMulti(candidate: Candidate) {
    if (!canRemove(candidate)) return;
    setMultiSelected((current) => {
      const next = new Set(current);
      if (next.has(candidate.id)) next.delete(candidate.id);
      else next.add(candidate.id);
      return next;
    });
  }

  async function removeMany() {
    if (!selectedRemovable.length || saving || dirty) return;
    if (!window.confirm(`Remove ${selectedRemovable.length} selected drawing${selectedRemovable.length === 1 ? "" : "s"} from the active labeling queue? Submitted drawings are protected.`)) return;

    setBusy(true);
    setActionMessage(`Removing ${selectedRemovable.length} selected drawing${selectedRemovable.length === 1 ? "" : "s"}...`);

    const results = await Promise.allSettled(
      selectedRemovable.map((candidate) =>
        labelingApi(`/api/structural-labeling/candidates/${candidate.id}/delete`, { method: "DELETE" }),
      ),
    );

    const removedIds = new Set(
      selectedRemovable
        .filter((_, index) => results[index].status === "fulfilled")
        .map((candidate) => candidate.id),
    );
    const failed = selectedRemovable.filter((_, index) => results[index].status === "rejected");

    setMultiSelected((current) => {
      const next = new Set(current);
      removedIds.forEach((id) => next.delete(id));
      return next;
    });

    if (selected && removedIds.has(selected)) {
      selectedRef.current = null;
      setSelected(null);
      setDetail(null);
      setQueueOpen(true);
    }

    setActionMessage(
      failed.length
        ? `Removed ${removedIds.size}. Failed to remove ${failed.length}: ${failed.map(labelOf).join(", ")}`
        : `Removed ${removedIds.size} selected drawing${removedIds.size === 1 ? "" : "s"}.`,
    );

    try {
      await refreshQueue();
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "Queue refresh failed");
    } finally {
      setBusy(false);
    }
  }

  return (
    <main className="labeling-page">
      <header className="labeling-header">
        <p>Authenticated workspace</p>
        <h1>Structural Labeling Studio</h1>
        <p>Label drawings here, save revisions, and submit them for owner review.</p>
        <details className="studio-help"><summary>How it works</summary><ol><li>Uploaded PDFs may receive automatic first-pass suggestions and open in In Progress. Review every proposed box.</li><li>For drawings without suggestions, confirm suitability and start labeling in the built-in editor: column, beam, or wall.</li><li>Save an employee revision and review its overlay on the source drawing.</li><li>Submit the saved revision for Owner QA.</li><li>Owner approves, requests changes, or rejects. Approval is not dataset admission or training readiness.</li></ol></details>
        {message && <p role="status" className="status-message">{message}</p>}
      </header>

      <section className="labeling-toolbar">
        <button type="button" onClick={() => setQueueOpen(true)}>Drawings ({candidates.length})</button>
        <button type="button" disabled={busy || saving || dirty} onClick={() => void Promise.all([refreshQueue(), ...(selected ? [refreshDetail(selected)] : [])]).catch(e => setMessage(e.message))}>Refresh</button>
        {(has("labeling.upload") || ownerCanReview) && <button type="button" aria-pressed={manage} onClick={() => setManage(v => !v)}>{has("labeling.upload") ? manage ? "Close upload & access" : "Upload & auto-label" : "Sources & access"}</button>}
      </section>
      {ownerMonitor && <section className="studio-owner-overview" aria-label="Owner work overview">
        <h2>Team work overview</h2>
        <div className="studio-owner-counts">
          <button type="button" onClick={() => { setFilter("not-started"); setEmployeeFilter(""); setQueueOpen(true); }}><strong>{notStartedCount}</strong> Not started / ready</button>
          <button type="button" onClick={() => { setFilter("gpt7-sent"); setEmployeeFilter(""); setQueueOpen(true); }}><strong>{sentCount}</strong> Sent to GPT-7 / YOLO inbox</button>
          <button type="button" onClick={() => { setFilter("labeling-in-progress"); setEmployeeFilter(""); setQueueOpen(true); }}><strong>{activeCount}</strong> In progress</button>
          <button type="button" onClick={() => { setFilter("submitted-for-owner-qa"); setEmployeeFilter(""); setQueueOpen(true); }}><strong>{waitingCount}</strong> Awaiting review</button>
          <button type="button" onClick={() => { setFilter("revision-required"); setEmployeeFilter(""); setQueueOpen(true); }}><strong>{correctionCount}</strong> Needs revision</button>
        </div>
        <p>Open any in-progress drawing to inspect saved labels before submission. Uploaded by and Labeling by identify different roles. GPT-7 handoff does not confirm admission or training.</p>
        {activityError && <p role="status">{activityError}</p>}
      </section>}
      {manage && has("labeling.upload") && <UploadDrawing canImportAssistantOutput={employeeCanAnnotate} onDone={() => void refreshQueue().catch(e => setMessage(e.message))} onMessage={setMessage} />}
      {manage && <StructuralLabelingPermissionAdmin />}
      {manage && has("labeling.upload") && (
        <section className="action-row" aria-label="Candidate multi-select actions">
          <button
            type="button"
            disabled={busy || saving || dirty || removableCandidates.length === 0}
            onClick={() => setMultiSelected(new Set(removableCandidates.map((candidate) => candidate.id)))}
          >
            Select removable ({removableCandidates.length})
          </button>
          <button
            type="button"
            disabled={busy || multiSelected.size === 0}
            onClick={() => setMultiSelected(new Set())}
          >
            Clear selection
          </button>
          <button
            type="button"
            className="danger-button"
            disabled={busy || saving || dirty || selectedRemovable.length === 0}
            onClick={() => void removeMany()}
          >
            Remove selected ({selectedRemovable.length})
          </button>
          <span>Submitted drawings are locked and cannot be selected for removal.</span>
        </section>
      )}

      <section className={`labeling-grid studio-grid${queueOpen ? " queue-open" : ""}`}>
        <aside className="candidate-queue">
          <h2>Drawings</h2>
          <label>Search drawings <input value={query} onChange={e => setQuery(e.target.value)} placeholder={ownerMonitor ? "Filename, project or employee" : "Filename or project"} /></label>
          <label>Show <select value={filter} onChange={e => {setFilter(e.target.value); setEmployeeFilter("");}}>
            {ownerMonitor && <option value="owner-active">Team work overview ({activeCount + waitingCount + correctionCount})</option>}
            <option value="tasks">Needs my action ({candidates.filter(needsAction).length})</option>
            <option value="gpt7-sent">Sent to GPT-7 / YOLO inbox ({sentCount})</option>
            <option value="not-started">Not started / ready ({notStartedCount})</option>
            <option value="all">All drawings ({candidates.length})</option>
            <option value="archive">Archive ({candidates.filter(c => FINAL.has(c.workflow_state)).length})</option>
            {Object.entries(STATUS).map(([value, label]) => <option key={value} value={value}>{label} ({candidates.filter(c => c.workflow_state === value).length})</option>)}
          </select></label>
          {ownerMonitor && <label>Employee (uploader or labeling actor) <select value={employeeFilter} onChange={e => {setEmployeeFilter(e.target.value); if(e.target.value) setFilter("all");}}><option value="">All employees</option>{employeeNames.map(name => <option key={name} value={name}>{name}</option>)}</select></label>}
          <p>{loading ? "Loading drawings…" : `${visibleCandidates.length} drawing(s)`}</p>
          <div className="candidate-list">
            {visibleCandidates.map((candidate) => {
              const removable = canRemove(candidate);
              const work = activity[candidate.id];
              return (
                <div
                  className={`candidate-card${candidate.id === selected ? " selected" : ""}`}
                  key={candidate.id}
                  role="button"
                  tabIndex={0}
                  onClick={() => selectDrawing(candidate.id)}
                  onKeyDown={(event) => {
                    if (event.key === "Enter" || event.key === " ") {
                      event.preventDefault();
                      selectDrawing(candidate.id);
                    }
                  }}
                >
                  {manage && has("labeling.upload") && (
                    <label onClick={(event) => event.stopPropagation()}>
                      <input
                        type="checkbox"
                        checked={multiSelected.has(candidate.id)}
                        disabled={!removable || busy}
                        onChange={() => toggleMulti(candidate)}
                        aria-label={`Select ${labelOf(candidate)} for removal`}
                      />{" "}
                      {removable ? "Select" : "Locked"}
                    </label>
                  )}
                  <strong title={labelOf(candidate)}>{labelOf(candidate)}</strong>
                  <small>
                    <span className="studio-status" data-state={candidate.workflow_state}>{statusLabel(candidate.workflow_state)}</span>
                    {candidate.page_index !== null ? ` · page ${candidate.page_index + 1}` : ""}
                  </small>
                  {ownerMonitor && <div className="studio-work-attribution"><small>Uploaded by: {activityError ? "Unavailable" : work?.uploadedBy || "Not recorded"}</small><small>Labeling by: {activityError ? "Unavailable" : work?.startedBy || "Not started / not recorded"}</small>{work?.lastSavedBy && <small>Last saved by: {work.lastSavedBy}</small>}{work?.lastSavedAt && <small>Rev. {work.revisionNo} · {dateLabel(work.lastSavedAt)}</small>}</div>}
                  {handedOff(candidate) && <small className="studio-status">Sent to GPT-7</small>}
                </div>
              );
            })}
          </div>
        </aside>

        <article className="candidate-detail">
          {selectedCandidate && <button className="studio-back" onClick={() => setQueueOpen(true)}>← Drawings</button>}
          {!selectedCandidate && <p>Select a candidate.</p>}
          {selectedCandidate && (
            <>
              <div className="candidate-heading">
                <h2>{labelOf(selectedCandidate)}</h2>
                <p><span className="studio-status" data-state={state}>{statusLabel(state)}</span> · {latestRevision ? `Revision ${latestRevision.revision_no}` : "No saved revision"} · {savedLabelCount} saved labels</p>
                {selectedCandidate.project_group_id && !selectedCandidate.project_group_id.startsWith("upload:") && <p>Project: {selectedCandidate.project_group_id}</p>}
                {ownerMonitor && <p><strong>Uploaded by:</strong> {activityError ? "Unavailable" : activity[selectedCandidate.id]?.uploadedBy || "Not recorded"}</p>}
                {handedOff(selectedCandidate) && <p><strong>Sent to GPT-7 inbox:</strong> {dateLabel(selectedCandidate.gpt7_exported_at ?? undefined)}. Dataset admission / training not confirmed.</p>}
                {state && ["revision-required", "owner-rejected"].includes(state) && <p className="studio-notice"><strong>Owner feedback:</strong> {reviewEvent?.reason || "No recorded reason available."} {dateLabel(reviewEvent?.created_at)}</p>}
                {state === "unsuitable-for-labeling" && <p className="studio-notice">{selectedCandidate.unsuitable_reason}</p>}
                {ownerMonitor && <div className="studio-work-attribution"><p><strong>Labeling by:</strong> {activityError ? "Unavailable" : activity[selectedCandidate.id]?.startedBy || "Not recorded"} · {dateLabel(activity[selectedCandidate.id]?.startedAt ?? undefined)}</p><p><strong>Last saved by:</strong> {activityError ? "Unavailable" : activity[selectedCandidate.id]?.lastSavedBy || "No current-cycle save recorded"} · {dateLabel(activity[selectedCandidate.id]?.lastSavedAt ?? undefined)}</p>{state === "labeling-in-progress" && <p>Owner monitoring only. Review actions become available after submission.</p>}</div>}
                {(!canEdit || historical) && <p>Read-only · {historical ? `Viewing revision ${viewRevision}` : statusLabel(state)}</p>}
                {dirty && <p className="studio-notice" role="status">Unsaved changes — save before submitting or reviewing.</p>}
                {!activeDetail && <p role="status">Loading drawing details…</p>}
                {employeeCanAnnotate && selectedCandidate.source_kind === "website-upload" && activeDetail?.candidate.source_mime_type === "application/pdf" &&
                  ["candidate", "suitable-for-labeling", "labeling-in-progress"].includes(state ?? "") &&
                  activeDetail?.revisions.length === 0 && (
                    <div className="action-row">
                      <button type="button" disabled={busy || saving || dirty || historical || !activeDetail} onClick={() => void runAutomaticFirstPass()}>
                        Run automatic first pass
                      </button>
                      <small>For an uploaded PDF with no existing labels. Suggestions are drafts and still need your review.</small>
                    </div>
                  )}
              </div>

              {manage && canRemove(selectedCandidate) && (
                <button className="danger-button" disabled={busy || saving || dirty} onClick={() => void removeOne()}>
                  Remove uploaded drawing
                </button>
              )}

              {!historical && state === "candidate" && employeeCanAnnotate && (
                <div className="action-row">
                  <button disabled={busy || !activeDetail || historical} onClick={() => void action("mark-suitable")}>
                    Suitable for labeling
                  </button>
                  <input
                    value={reason}
                    onChange={(event) => setReason(event.target.value)}
                    placeholder="Unsuitable reason"
                  />
                  <button
                    disabled={busy || !activeDetail || historical || !reason.trim() || dirty || saving}
                    onClick={() => void action("mark-unsuitable", reason)}
                  >
                    Unsuitable for labeling
                  </button>
                </div>
              )}

              {!historical && (state === "suitable-for-labeling" || state === "revision-required") &&
                employeeCanAnnotate && (
                  <button disabled={busy || !activeDetail || historical} onClick={() => void action("start-labeling")}>
                    Start / Resume Labeling
                  </button>
                )}

              {activeDetail && (
                latestRevision?.revision_kind === "automatic-suggestion" && !historical ? (
                  <div className="studio-assistant-draft" role="status">
                    <strong>Automatic first-pass suggestions</strong>
                    <p>These boxes are proposals for review, not approved labels. Check every box, add or remove items as needed, then save an employee revision before submitting for Owner QA.</p>
                  </div>
                ) : null
              )}

              {activeDetail && (
                <AnnotationEditor
                  key={`${selectedCandidate.id}:${viewRevision ?? "current"}`}
                  candidate={activeDetail.candidate}
                  revisions={shownRevisions}
                  canEdit={canEdit && !historical && !busy}
                  onDirtyChange={setDirty}
                  onSavingChange={setSaving}
                  onSaved={() => {
                    void refreshDetail(selectedCandidate.id).catch(e => setMessage(e.message));
                    void refreshQueue().catch(e => setMessage(e.message));
                  }}
                  onMessage={setMessage}
                />
              )}

              {!historical && activeDetail && state === "labeling-in-progress" && has("labeling.submit") && (
                <section className="action-panel">
                  <p>Save the current labels first. Only saved revision labels are transferred to Owner QA.</p>
                  <button
                    disabled={busy || savedLabelCount === 0 || dirty || saving}
                    onClick={() => void action("submit-owner-qa")}
                  >
                    Submit saved labels for Owner QA
                  </button>
                  {savedLabelCount === 0 && <p className="warning">No saved labels are available for submission.</p>}
                </section>
              )}

              {!historical && activeDetail && state === "submitted-for-owner-qa" && ownerCanReview && (
                <section className="action-panel">
                  <h3>Owner QA</h3>
                  {savedLabelCount === 0 ? (
                    <p className="warning">This legacy submission contains no saved labels. Request a revision instead of approving it.</p>
                  ) : (
                    <p>{savedLabelCount} saved label(s) are available for review.</p>
                  )}
                  <button disabled={busy || savedLabelCount === 0 || dirty || saving} onClick={() => void action("approve")}>
                    Approve
                  </button>
                  <input
                    value={reason}
                    onChange={(event) => setReason(event.target.value)}
                    placeholder="Reason for reject/revision"
                  />
                  <button disabled={busy || !reason.trim() || dirty || saving} onClick={() => void action("reject", reason)}>
                    Reject
                  </button>
                  <button disabled={busy || !reason.trim() || dirty || saving} onClick={() => void action("request-revision", reason)}>
                    Revision Required
                  </button>
                </section>
              )}

              {!historical && ownerMonitor && state === "owner-approved" && !handedOff(selectedCandidate) && <Gpt7HandoffRecovery key={selectedCandidate.id} candidateId={selectedCandidate.id} onComplete={() => { void refreshQueue().catch(e => setMessage(e.message)); void refreshDetail(selectedCandidate.id).catch(e => setMessage(e.message)); }} />}
              {ownerMonitor && state === "owner-approved" && <section className="action-panel"><h3>Recall &amp; Request Revision</h3><p>{handedOff(selectedCandidate) ? "This drawing has been sent to GPT-7. Withdrawal must be acknowledged by GPT-7 before returning it for revision." : "Reopening requires a coordinated cancellation of any queued or in-flight GPT-7 handoff."} The existing approval and revision history will be preserved.</p><p>Reopen is not yet enabled; no dataset or approval status is changed here.</p></section>}
              {actionMessage && <p role="status" aria-live="polite" className="action-message">{actionMessage}</p>}

              <section className="studio-history" aria-label="Revision history">
                <h3>Revision history</h3>
                <button disabled={busy || saving} onClick={() => recall(null)} aria-pressed={viewRevision === null}>Current revision</button>
                {[...(activeDetail?.revisions ?? [])].reverse().map(r => <button key={r.revision_no} disabled={busy || saving} className="studio-revision" aria-pressed={viewRevision === r.revision_no} onClick={() => recall(r.revision_no)}>
                  <strong>Revision {r.revision_no}{r.revision_no === latestRevision?.revision_no ? " · Latest" : ""}</strong>
                  <small>{r.revision_kind?.replaceAll("-", " ") || "Saved revision"} · {dateLabel(r.created_at)}</small>
                  <small>{["column", "beam", "wall"].map(c => `${r.annotations.filter(a => a.class === c).length} ${c}`).join(" · ")}</small>
                </button>)}
                <h3>Review activity</h3>
                {[...(activeDetail?.audit ?? [])].reverse().map((e, i) => <div className="studio-event" key={e.event_id ?? i}>
                  <strong>{statusLabel(e.new_state)}</strong><small>{e.actor_role || "Recorded actor"} · {dateLabel(e.created_at)}</small>
                  {e.reason && <p>{e.reason}</p>}
                </div>)}
                
              </section>
            </>
          )}
        </article>
      </section>
    </main>
  );
}
