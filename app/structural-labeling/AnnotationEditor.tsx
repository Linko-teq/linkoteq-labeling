"use client";

import EnhancedAnnotationEditor from "./EnhancedAnnotationEditor";
import type { Annotation, TransformMetadata } from "../../lib/structural-labeling/contract";

type Candidate = {
  id: string;
  page_index: number | null;
  workflow_state: string;
  transform_metadata: unknown;
};
type Revision = {
  annotations: Annotation[];
  transform_metadata: TransformMetadata;
  revision_no: number;
  revision_kind: string;
};
export default function AnnotationEditor(props: {
  candidate: Candidate;
  revisions: Revision[];
  canEdit: boolean;
  onDirtyChange?: (dirty: boolean) => void;
  onSavingChange?: (saving: boolean) => void;
  onSaved: () => void;
  onMessage: (message: string) => void;
}) {
  return <EnhancedAnnotationEditor {...props} />;
}
