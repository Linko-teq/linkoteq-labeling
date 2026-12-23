import { redirect } from "next/navigation";

// Keep old bookmarks working. The native editor is the operational entry point.
// Legacy import components and contracts are retained for rollback.
export default function RegionKitPage() {
  redirect("/structural-labeling");
}
