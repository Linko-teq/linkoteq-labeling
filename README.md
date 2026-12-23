# Linkoteq Labeling

Development copy of Main-website at 35e0e479a2d6ff8a7d93f0c4f18d70c84e63297b. No automatic sync or deployment.

## Local setup

Use Node 24. Run `npm ci`, `npm test`, `npm run build`, `npm run typecheck` and `npm run dev`.
Visit the root to sign in with a test account. Open /structural-labeling for the native editor. The legacy RegionKit URL redirects there, matching the website. Its components remain available in source for maintenance.

For authenticated testing configure NEXT_PUBLIC_SUPABASE_URL and NEXT_PUBLIC_SUPABASE_ANON_KEY in .env.local for an isolated test project with the existing labeling schema, permissions, RPCs and storage. The empty shell builds without them. Set LABELING_OWNER_EMAIL server-side only for authorized diagnostics. The diagnostic endpoint fails closed without it. Keep production secrets, private plans and datasets out of this public repository. Use synthetic evidence only.

## Integration

The app, API and library retain their website paths. The root sign-in, minimal Supabase adapter and Next configuration belong to this standalone project. Do not overwrite shared website files. The worker Dockerfile includes Phase 2 dependencies. Queue, external dispatch, GitHub handoff, storage and database access require separately provisioned test services. No production workflows are included.

Branch from this extraction for development. Submit changes for review. A website maintainer must review the diff against the pinned source, port only approved labeling changes to a separate website PR and verify auth, cross-user isolation, uploads, annotations, review and export in preview. Keep proposed detections distinct from observed evidence and reconstructed geometry. Approval does not admit data or authorize training. Closing this draft leaves production untouched.
