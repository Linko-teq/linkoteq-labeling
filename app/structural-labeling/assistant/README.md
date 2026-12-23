# Automatic first-pass labeling assistant

This folder contains the inspected PDF detector from the Linkoteq desktop assistant and a private queue worker that converts its proposals to the existing Structural Labeling annotation format. The Next.js editor remains the review surface; the worker does not save employee revisions, submit for Owner QA, approve candidates, admit YOLO data, or train a model.

## What happens

1. An authenticated employee uploads a PDF through the existing private upload flow.
2. The upload route creates its source/page candidates and enqueues one private assistant job per page.
3. The worker claims jobs from Supabase, downloads the PDF from the private source bucket, verifies the SHA-256 hash, and runs local vector and geometric detection.
4. Valid proposals are stored separately as an automatic suggestion. A candidate with proposals moves to **In Progress** and opens with those boxes over the source drawing.
5. An employee checks every suggestion, edits or adds boxes, then saves an employee revision. Only that saved revision can be submitted for Owner QA.

If the detector finds no boxes, or a job fails, the candidate stays available for the existing manual labeling path. Image uploads are not sent to this PDF worker. Scanned PDFs use geometric detection; this Linux worker does not use the desktop application's Windows OCR or optional local Ollama vision pass.

## Importing existing desktop output

In the Structural Labeling Studio, choose **Sources & access → Import existing assistant output** and select a `proposals.json` from the desktop app's output folder. The API matches the JSON's source hash and one-based page number to an uploaded private candidate, checks the displayed page dimensions and rotation, validates every box, and then opens the candidate in **In Progress** for review.

## Run the worker

Build the Docker image from the repository root with this Dockerfile:

```sh
docker build -f app/structural-labeling/assistant/Dockerfile -t linkoteq-structural-labeling-assistant .
```

Run one worker instance with these environment variables:

- `SUPABASE_URL`
- `SUPABASE_SERVICE_ROLE_KEY` (private service environment only; never a browser or public variable)
- Optional `POLL_SECONDS` (default 4)

The matching Supabase migration must be applied before accepting uploads. For the free GitHub Actions runner, configure the repository secret `SUPABASE_SERVICE_ROLE_KEY`, then run `python app/structural-labeling/assistant/worker.py --drain --max-jobs 40`. The GitHub Actions workflow also runs hourly as a recovery poll. Upload requests can wake it immediately after `GITHUB_ACTIONS_DISPATCH_TOKEN` is added to the website's server environment. See [GITHUB_ACTIONS_SETUP.md](./GITHUB_ACTIONS_SETUP.md).

The worker also supports the original long-running mode (the default) for a private background worker. Do not expose it as an unauthenticated HTTP endpoint. It processes one page at a time and retries transient failures up to three attempts.

## Source and data boundary

Only application code and its dependency manifest are included here. The uploaded archive also contained bundled virtual environments, `node_modules`, plan PDFs, derived previews, and proposal/reference JSON tied to actual drawings. Those artifacts are not copied into this public repository. The source PDFs and derived labeling data remain in the private Structural Labeling storage and database. The detector uses no reference files by default; any future reference set must use a private data store.
