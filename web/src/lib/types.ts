// Copyright 2026 Tauric Research
// SPDX-License-Identifier: Apache-2.0

export interface FirebaseConfig {
  api_key: string;
  auth_domain: string;
  project_id: string;
}

export interface AuthConfig {
  firebase: FirebaseConfig | null;
  dev_auth_enabled: boolean;
}

export interface User {
  id: string;
  display_name: string;
  email: string | null;
}

export interface AuthResponse {
  user: User;
  csrf_token: string;
  council_available?: boolean;
}

export interface Workspace {
  id: string;
  slug: string;
  name: string;
  role: "owner" | "member" | string;
  default_period_budget: number;
}

export interface IdeaSummary {
  id: string;
  name: string;
  description: string;
}

export interface Idea extends IdeaSummary {
  instructions: string;
}

export type IdeaInput = Omit<Idea, "id">;

export interface IdeaLibrary {
  items: IdeaSummary[];
  loading: boolean;
  failed: boolean;
  reload: () => void;
}

export type RunStatus =
  | "queued"
  | "running"
  | "completed"
  | "failed"
  | "interrupted"
  | "cancelled";

export interface LatestRunRef {
  id: string;
  status: RunStatus;
  session_seq: number;
}

export interface SessionSummary {
  id: string;
  title: string;
  created_by: string;
  context_version: number;
  created_at: string;
  updated_at: string;
  latest_run: LatestRunRef | null;
}

export interface SessionMeta {
  id: string;
  workspace_id: string;
  title: string;
  created_by: string;
  context_version: number;
  created_at: string;
  updated_at: string;
}

export interface AttachmentRef {
  id: string;
  filename: string;
  media_type: string;
  kind: "image" | "pdf" | "text";
  size_bytes: number;
  content_url: string;
  created_at: string;
}

export interface PendingClarification {
  request_id: string;
  expires_at: string;
  questions: {
    id: string;
    question: string;
    header: string;
    options: { label: string; description: string }[];
  }[];
}

export interface ClarificationAnswer {
  id: string;
  answer: string;
}

export interface RunRecord {
  id: string;
  workspace_id: string;
  session_id: string;
  requested_by: string;
  retry_of_run_id: string | null;
  status: RunStatus;
  question: string;
  mode: string;
  idea?: Pick<IdeaSummary, "id" | "name"> | null;
  session_seq: number;
  base_context_version: number;
  cursor: number;
  attachments?: AttachmentRef[];
  waiting_for_answer?: boolean;
  pending_clarification?: PendingClarification | null;
  error_code: string | null;
  error_message: string | null;
  created_at: string;
  started_at: string | null;
  cancel_requested_at?: string | null;
  finished_at: string | null;
  status_url: string;
  events_url: string;
  sources_url: string;
  report_url: string | null;
}

export interface SessionDetailResponse {
  session: SessionMeta;
  runs: RunRecord[];
}

export interface RunSource {
  index: number;
  url: string;
  title: string;
  as_of: string | null;
  evidence_id: string | null;
  first_run_id: string;
}

export interface EvidenceSummary {
  id: string;
  tool: string;
  provenance: Record<string, unknown>;
  recorded_at: string;
}

export interface Publication {
  title: string;
  url: string;
}

export interface RunSourcesResponse {
  publications: Publication[];
  sources: RunSource[];
  evidence: EvidenceSummary[];
}

export interface ReportSummary {
  ticker?: string;
  rating?: string;
  confidence?: string;
  price?: string;
  as_of?: string;
}

export interface ReportPayload {
  workspace_id: string;
  run_id: string;
  body_markdown: string;
  summary?: ReportSummary | null;
  model: string;
  mode: string;
  elapsed_s: number | null;
  created_at: string;
}

export interface MemberRecord {
  user_id: string;
  display_name: string;
  email: string | null;
  role: string;
  active: boolean;
  created_at: string;
  revoked_at: string | null;
}

export interface InviteResponse {
  invite_id: string;
  token: string;
  role: string;
  expires_at: string;
}

export interface UsageRunEntry {
  id: string;
  status: RunStatus;
  reserved_amount: number;
  settled_amount: number | null;
  usage_status: string;
  created_at: string;
}

export interface UsageSummary {
  unit: string;
  period_start: string;
  budget_limit: number;
  reserved: number;
  used: number;
  remaining: number;
  recent_runs: UsageRunEntry[];
}

export interface AuditEvent {
  id: string;
  actor_user_id: string | null;
  action: string;
  target_type: string;
  target_id: string;
  metadata: Record<string, unknown>;
  created_at: string;
}

export interface PlanItemData {
  step: string;
  status: string;
}

export interface HostedEventFrame {
  seq: number;
  kind: string;
  data: Record<string, unknown>;
}

export type ConnectionState = "idle" | "live" | "reconnecting" | "closed";
