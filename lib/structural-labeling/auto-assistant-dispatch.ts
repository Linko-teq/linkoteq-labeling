const WORKFLOW_URL =
  "https://api.github.com/repos/Linko-teq/Main-website/actions/workflows/structural-labeling-auto-assistant.yml/dispatches";

/** Wake the private GitHub Actions worker after a PDF has been queued. */
export async function dispatchAutomaticAssistantWorker(): Promise<boolean> {
  const token = process.env.GITHUB_ACTIONS_DISPATCH_TOKEN?.trim();
  if (!token) return false;

  try {
    const response = await fetch(WORKFLOW_URL, {
      method: "POST",
      headers: {
        Accept: "application/vnd.github+json",
        Authorization: `Bearer ${token}`,
        "X-GitHub-Api-Version": "2022-11-28",
        "Content-Type": "application/json",
      },
      body: JSON.stringify({ ref: "main" }),
      cache: "no-store",
      signal: AbortSignal.timeout(5000),
    });
    return response.status === 204;
  } catch {
    // The queue is durable; the scheduled workflow will pick up this job later.
    return false;
  }
}
