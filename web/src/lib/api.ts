// Copyright 2026 Tauric Research
// SPDX-License-Identifier: Apache-2.0

import { t } from "./i18n.ts";
import type {
  AttachmentRef,
  AuditEvent,
  AuthConfig,
  AuthResponse,
  ClarificationAnswer,
  HostedEventFrame,
  Idea,
  IdeaInput,
  IdeaSummary,
  InviteResponse,
  MemberRecord,
  ReportPayload,
  RunRecord,
  RunSourcesResponse,
  SessionDetailResponse,
  SessionMeta,
  SessionSummary,
  UsageSummary,
  Workspace,
} from "./types.ts";

export class ApiError extends Error {
  readonly status: number;
  readonly code: string;

  constructor(status: number, code: string, message: string) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
  }
}

export async function parseErrorResponse(res: Response): Promise<ApiError> {
  const fallback = t("api.requestFailed", { status: res.status });
  try {
    const body = (await res.json()) as { detail?: unknown };
    if (typeof body?.detail === "string") {
      return new ApiError(res.status, "http_error", body.detail);
    }
    if (Array.isArray(body?.detail)) {
      const messages = body.detail
        .map((item) =>
          item && typeof item === "object" && typeof (item as { msg?: unknown }).msg === "string"
            ? (item as { msg: string }).msg
            : null,
        )
        .filter((m): m is string => Boolean(m));
      if (messages.length > 0) {
        return new ApiError(res.status, "validation_error", messages.join("; "));
      }
    } else if (body?.detail && typeof body.detail === "object") {
      const d = body.detail as { code?: unknown; message?: unknown };
      return new ApiError(
        res.status,
        typeof d.code === "string" ? d.code : "http_error",
        typeof d.message === "string" ? d.message : fallback,
      );
    }
  } catch {
    // Response may not be JSON; keep HTTP fallback.
  }
  return new ApiError(res.status, "http_error", fallback);
}

let _csrfToken = "";

export function setCsrfToken(token: string): void {
  _csrfToken = token;
}

export function makeRequestKey(): string {
  if (typeof globalThis.crypto?.randomUUID === "function") {
    return globalThis.crypto.randomUUID();
  }
  return `req-${Date.now()}-${Math.random().toString(16).slice(2, 10)}`;
}

async function apiJson<T>(path: string, init: RequestInit = {}): Promise<T> {
  const method = (init.method || "GET").toUpperCase();
  const headers = new Headers(init.headers);
  if (init.body !== undefined && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }
  if (method !== "GET" && method !== "HEAD" && _csrfToken) {
    headers.set("X-CSRF-Token", _csrfToken);
  }
  const res = await fetch(path, {
    ...init,
    method,
    headers,
    credentials: "same-origin",
  });
  if (!res.ok) {
    throw await parseErrorResponse(res);
  }
  return (await res.json()) as T;
}

export async function getAuthConfig(): Promise<AuthConfig> {
  return apiJson<AuthConfig>("/api/v1/auth/config");
}

export async function checkEmail(email: string): Promise<void> {
  await apiJson<{ ok: boolean }>("/api/v1/auth/email-check", {
    method: "POST",
    body: JSON.stringify({ email }),
  });
}

export async function firebaseLogin(idToken: string): Promise<AuthResponse> {
  const data = await apiJson<AuthResponse>("/api/v1/auth/firebase", {
    method: "POST",
    body: JSON.stringify({ id_token: idToken }),
  });
  setCsrfToken(data.csrf_token);
  return data;
}

export async function getMe(): Promise<AuthResponse> {
  const data = await apiJson<AuthResponse>("/api/v1/auth/me");
  setCsrfToken(data.csrf_token);
  return data;
}

export async function devLogin(payload: {
  subject: string;
  display_name: string;
  email?: string | null;
}): Promise<AuthResponse> {
  const data = await apiJson<AuthResponse>("/api/v1/auth/dev-login", {
    method: "POST",
    body: JSON.stringify(payload),
  });
  setCsrfToken(data.csrf_token);
  return data;
}

export async function logout(): Promise<void> {
  await apiJson<{ ok: boolean }>("/api/v1/auth/logout", { method: "POST" });
  setCsrfToken("");
}

export async function listWorkspaces(): Promise<Workspace[]> {
  const data = await apiJson<{ workspaces: Workspace[] }>("/api/v1/workspaces");
  return data.workspaces;
}

export async function listSessions(
  workspaceId: string,
  signal?: AbortSignal,
): Promise<SessionSummary[]> {
  const data = await apiJson<{ sessions: SessionSummary[] }>(
    `/api/v1/workspaces/${encodeURIComponent(workspaceId)}/sessions?limit=50`,
    { signal },
  );
  return data.sessions;
}

function ideasPath(workspaceId: string, ideaId?: string): string {
  const root = `/api/v1/workspaces/${encodeURIComponent(workspaceId)}/ideas`;
  return ideaId ? `${root}/${encodeURIComponent(ideaId)}` : root;
}

export async function listIdeas(workspaceId: string): Promise<IdeaSummary[]> {
  const data = await apiJson<{ ideas: IdeaSummary[] }>(ideasPath(workspaceId));
  return data.ideas;
}

export function getIdea(workspaceId: string, ideaId: string): Promise<Idea> {
  return apiJson(ideasPath(workspaceId, ideaId));
}

export function saveIdea(workspaceId: string, input: IdeaInput, ideaId?: string): Promise<Idea> {
  return apiJson(ideasPath(workspaceId, ideaId), {
    method: ideaId ? "PUT" : "POST",
    body: JSON.stringify(input),
  });
}

export async function deleteIdea(workspaceId: string, ideaId: string): Promise<void> {
  await apiJson(ideasPath(workspaceId, ideaId), { method: "DELETE" });
}

export async function createSession(
  workspaceId: string,
  payload: {
    title?: string;
    question?: string;
    request_key?: string;
    mode?: string;
    attachment_ids?: string[];
    idea_id?: string;
  },
): Promise<{ session: SessionMeta; run: RunRecord | null }> {
  return apiJson(`/api/v1/workspaces/${encodeURIComponent(workspaceId)}/sessions`, {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export async function getSession(
  workspaceId: string,
  sessionId: string,
): Promise<SessionDetailResponse> {
  return apiJson(
    `/api/v1/workspaces/${encodeURIComponent(workspaceId)}/sessions/${encodeURIComponent(sessionId)}?recent=true`,
  );
}

export async function renameSession(
  workspaceId: string,
  sessionId: string,
  title: string,
): Promise<SessionMeta> {
  const data = await apiJson<{ session: SessionMeta }>(
    `/api/v1/workspaces/${encodeURIComponent(workspaceId)}/sessions/${encodeURIComponent(sessionId)}`,
    { method: "PATCH", body: JSON.stringify({ title }) },
  );
  return data.session;
}

export async function deleteSession(workspaceId: string, sessionId: string): Promise<void> {
  await apiJson(
    `/api/v1/workspaces/${encodeURIComponent(workspaceId)}/sessions/${encodeURIComponent(sessionId)}`,
    { method: "DELETE" },
  );
}

export async function uploadAttachment(
  workspaceId: string,
  file: File,
  sessionId?: string,
): Promise<AttachmentRef> {
  const params = new URLSearchParams({ filename: file.name || "attachment" });
  if (sessionId) {
    params.set("session_id", sessionId);
  }
  const headers = new Headers({
    "Content-Type": file.type || "application/octet-stream",
  });
  if (_csrfToken) {
    headers.set("X-CSRF-Token", _csrfToken);
  }
  const res = await fetch(
    `/api/v1/workspaces/${encodeURIComponent(workspaceId)}/attachments?${params.toString()}`,
    {
      method: "POST",
      headers,
      body: file,
      credentials: "same-origin",
    },
  );
  if (!res.ok) {
    throw await parseErrorResponse(res);
  }
  const data = (await res.json()) as { attachment: AttachmentRef };
  return data.attachment;
}

export async function deleteAttachment(
  workspaceId: string,
  attachmentId: string,
): Promise<void> {
  await apiJson(
    `/api/v1/workspaces/${encodeURIComponent(workspaceId)}/attachments/${encodeURIComponent(attachmentId)}`,
    { method: "DELETE" },
  );
}

export async function createRun(
  workspaceId: string,
  sessionId: string,
  payload: {
    question: string;
    request_key: string;
    mode?: string;
    attachment_ids?: string[];
    idea_id?: string;
  },
): Promise<{ run: RunRecord; deduplicated: boolean }> {
  return apiJson(
    `/api/v1/workspaces/${encodeURIComponent(workspaceId)}/sessions/${encodeURIComponent(sessionId)}/runs`,
    {
      method: "POST",
      body: JSON.stringify(payload),
    },
  );
}

export async function getRun(workspaceId: string, runId: string): Promise<RunRecord> {
  const data = await apiJson<{ run: RunRecord }>(
    `/api/v1/workspaces/${encodeURIComponent(workspaceId)}/runs/${encodeURIComponent(runId)}`,
  );
  return data.run;
}

export async function answerRun(
  workspaceId: string,
  runId: string,
  requestId: string,
  answers: ClarificationAnswer[],
): Promise<void> {
  await apiJson(`/api/v1/workspaces/${encodeURIComponent(workspaceId)}/runs/${encodeURIComponent(runId)}/answer`, {
    method: "POST",
    body: JSON.stringify({ request_id: requestId, answers }),
  });
}

export async function getRunSources(
  workspaceId: string,
  runId: string,
  signal?: AbortSignal,
): Promise<RunSourcesResponse> {
  return apiJson(
    `/api/v1/workspaces/${encodeURIComponent(workspaceId)}/runs/${encodeURIComponent(runId)}/sources`,
    { signal },
  );
}

export async function getReport(workspaceId: string, runId: string): Promise<ReportPayload> {
  const data = await apiJson<{ report: ReportPayload }>(
    `/api/v1/workspaces/${encodeURIComponent(workspaceId)}/runs/${encodeURIComponent(runId)}/report?inline=true`,
  );
  return data.report;
}

export async function downloadReportMarkdown(workspaceId: string, runId: string): Promise<void> {
  const res = await fetch(
    `/api/v1/workspaces/${encodeURIComponent(workspaceId)}/runs/${encodeURIComponent(runId)}/report?format=markdown`,
    { credentials: "same-origin" },
  );
  if (!res.ok) {
    throw await parseErrorResponse(res);
  }
  const blob = await res.blob();
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = `qua-report-${runId}.md`;
  document.body.appendChild(a);
  a.click();
  a.remove();
  globalThis.setTimeout(() => URL.revokeObjectURL(url), 1000);
}

export async function cancelRun(workspaceId: string, runId: string): Promise<RunRecord> {
  const data = await apiJson<{ run: RunRecord }>(
    `/api/v1/workspaces/${encodeURIComponent(workspaceId)}/runs/${encodeURIComponent(runId)}/cancel`,
    { method: "POST" },
  );
  return data.run;
}

export async function retryRun(
  workspaceId: string,
  runId: string,
  request_key: string,
): Promise<{ run: RunRecord; deduplicated: boolean }> {
  return apiJson(
    `/api/v1/workspaces/${encodeURIComponent(workspaceId)}/runs/${encodeURIComponent(runId)}/retry`,
    {
      method: "POST",
      body: JSON.stringify({ request_key }),
    },
  );
}

export async function listMembers(workspaceId: string): Promise<MemberRecord[]> {
  const data = await apiJson<{ members: MemberRecord[] }>(
    `/api/v1/workspaces/${encodeURIComponent(workspaceId)}/members`,
  );
  return data.members;
}

export async function createInvite(
  workspaceId: string,
  payload: { role: "member" | "owner"; email_hint?: string | null; expires_hours: number },
): Promise<InviteResponse> {
  return apiJson(`/api/v1/workspaces/${encodeURIComponent(workspaceId)}/invites`, {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export async function acceptInvite(token: string): Promise<{ workspace_id: string; role: string }> {
  return apiJson("/api/v1/invites/accept", {
    method: "POST",
    body: JSON.stringify({ token }),
  });
}

export async function revokeMember(workspaceId: string, targetUserId: string): Promise<void> {
  await apiJson(
    `/api/v1/workspaces/${encodeURIComponent(workspaceId)}/members/${encodeURIComponent(targetUserId)}/revoke`,
    { method: "POST" },
  );
}

export async function getUsage(workspaceId: string): Promise<UsageSummary> {
  return apiJson(`/api/v1/workspaces/${encodeURIComponent(workspaceId)}/usage`);
}

export async function getAudit(workspaceId: string, limit = 50): Promise<AuditEvent[]> {
  const data = await apiJson<{ events: AuditEvent[] }>(
    `/api/v1/workspaces/${encodeURIComponent(workspaceId)}/audit?limit=${limit}`,
  );
  return data.events;
}

export function parseSseFrames(buffer: string): {
  frames: HostedEventFrame[];
  remainder: string;
} {
  const normalized = buffer.replace(/\r\n/g, "\n");
  const parts = normalized.split("\n\n");
  const remainder = parts.pop() ?? "";
  const frames: HostedEventFrame[] = [];

  for (const block of parts) {
    const lines = block.split("\n").filter((l) => l.length > 0 && !l.startsWith(":"));
    if (lines.length === 0) {
      continue;
    }
    let seq = 0;
    let kind = "message";
    const dataLines: string[] = [];
    for (const line of lines) {
      if (line.startsWith("id:")) {
        const parsed = Number.parseInt(line.slice(3).trim(), 10);
        if (Number.isFinite(parsed)) {
          seq = parsed;
        }
      } else if (line.startsWith("event:")) {
        kind = line.slice(6).trim();
      } else if (line.startsWith("data:")) {
        dataLines.push(line.slice(5).trimStart());
      }
    }
    if (dataLines.length > 0) {
      try {
        const data = JSON.parse(dataLines.join("\n")) as Record<string, unknown>;
        frames.push({ seq, kind, data });
      } catch {
        // Ignore malformed partial JSON frame.
      }
    }
  }
  return { frames, remainder };
}

const TERMINAL_RUN_STATUS = new Set(["completed", "failed", "interrupted", "cancelled"]);

export async function streamRunEvents(opts: {
  workspaceId: string;
  runId: string;
  initialCursor?: number;
  replayOnly?: boolean;
  signal: AbortSignal;
  onEvent: (frame: HostedEventFrame) => void;
  onConnectionState?: (state: "live" | "reconnecting" | "closed") => void;
  onFatalError?: (err: ApiError) => void;
}): Promise<void> {
  let cursor = opts.initialCursor ?? 0;
  let sawDone = false;
  let attempts = 0;
  let cleanRetries = 0;

  while (!opts.signal.aborted && !sawDone) {
    try {
      const headers: Record<string, string> = {};
      if (cursor > 0) {
        headers["Last-Event-ID"] = String(cursor);
      }
      const url = `/api/v1/workspaces/${encodeURIComponent(opts.workspaceId)}/runs/${encodeURIComponent(opts.runId)}/events`;
      const res = await fetch(url, {
        headers,
        signal: opts.signal,
        credentials: "same-origin",
      });
      if (!res.ok) {
        throw await parseErrorResponse(res);
      }
      if (!res.body) {
        throw new ApiError(500, "stream_unavailable", t("api.streamUnavailable"));
      }

      attempts = 0;
      opts.onConnectionState?.("live");
      const reader = res.body.getReader();
      const decoder = new TextDecoder();
      let buffer = "";
      let eof = false;

      const emitFrames = (frames: HostedEventFrame[]) => {
        for (const frame of frames) {
          if (frame.seq > cursor) {
            cursor = frame.seq;
          }
          if (frame.kind === "done" && !frame.data.status) {
            continue;
          }
          opts.onEvent(frame);
          if (frame.kind === "done") {
            sawDone = true;
          }
        }
      };

      try {
        while (!opts.signal.aborted && !sawDone) {
          const { done, value } = await reader.read();
          if (done) {
            eof = true;
            buffer += decoder.decode();
            if (buffer.trim()) {
              emitFrames(parseSseFrames(`${buffer}\n\n`).frames);
            }
            break;
          }
          buffer += decoder.decode(value, { stream: true });
          const { frames, remainder } = parseSseFrames(buffer);
          buffer = remainder;
          emitFrames(frames);
        }
      } finally {
        if (!eof) {
          await reader.cancel().catch(() => {});
        }
      }

      if (opts.replayOnly) {
        break;
      }
      if (!sawDone && !opts.signal.aborted) {
        const latest = await getRun(opts.workspaceId, opts.runId);
        if (opts.signal.aborted) {
          break;
        }
        if (TERMINAL_RUN_STATUS.has(latest.status)) {
          opts.onEvent({
            seq: Math.max(cursor, latest.cursor),
            kind: "done",
            data: {
              status: latest.status,
              report_available: latest.status === "completed",
              error_code: latest.error_code,
            },
          });
          sawDone = true;
          break;
        }
        cleanRetries += 1;
        opts.onConnectionState?.("reconnecting");
        await sleepWithSignal(400 * 2 ** Math.min(cleanRetries - 1, 4), opts.signal);
      }
    } catch (err) {
      if (opts.signal.aborted) {
        break;
      }
      if (opts.replayOnly || (err instanceof ApiError && [400, 401, 403, 404, 410].includes(err.status))) {
        opts.onFatalError?.(
          err instanceof ApiError ? err : new ApiError(0, "network_error", t("api.loadActivityFailed")),
        );
        opts.onConnectionState?.("closed");
        return;
      }
      attempts += 1;
      if (attempts > 6) {
        opts.onFatalError?.(
          err instanceof ApiError
            ? err
            : new ApiError(0, "network_error", t("api.streamInterrupted")),
        );
        opts.onConnectionState?.("closed");
        return;
      }
      opts.onConnectionState?.("reconnecting");
      await sleepWithSignal(Math.min(3000, 350 * attempts), opts.signal);
    }
  }
  opts.onConnectionState?.("closed");
}

function sleepWithSignal(ms: number, signal: AbortSignal): Promise<void> {
  return new Promise((resolve) => {
    if (signal.aborted) {
      resolve();
      return;
    }
    const timer = globalThis.setTimeout(resolve, ms);
    signal.addEventListener(
      "abort",
      () => {
        globalThis.clearTimeout(timer);
        resolve();
      },
      { once: true },
    );
  });
}
