// Copyright 2026 Tauric Research
// SPDX-License-Identifier: Apache-2.0

import type { SessionSummary } from "./types.ts";

export interface SessionListScope {
  workspaceId: string;
  userId: string;
}

type RefreshReason = "load" | "completed" | "poll";
type UpdateSessions = (previous: SessionSummary[]) => SessionSummary[];

export function createSessionListLoader(
  activeScope: () => SessionListScope | null,
  fetchSessions: (workspaceId: string, signal: AbortSignal) => Promise<SessionSummary[]>,
  setSessions: (next: SessionSummary[] | UpdateSessions) => void,
  onError: (error: unknown, reason: RefreshReason) => void,
) {
  let pending: { controller: AbortController; reason: RefreshReason } | undefined;

  function cancel() {
    const previous = pending;
    pending = undefined;
    previous?.controller.abort();
  }

  async function refresh(scope: SessionListScope | null, reason: RefreshReason) {
    if (scope === null || scope !== activeScope() || (reason === "poll" && pending)) return;
    cancel();
    const request = { controller: new AbortController(), reason };
    pending = request;
    const isCurrent = () => pending === request && activeScope() === scope;
    try {
      const sessions = await fetchSessions(scope.workspaceId, request.controller.signal);
      if (isCurrent()) setSessions(sessions);
    } catch (error) {
      if (isCurrent()) onError(error, reason);
    } finally {
      if (pending === request) pending = undefined;
    }
  }

  function update(scope: SessionListScope | null, change: UpdateSessions) {
    if (scope === null || scope !== activeScope()) return;
    // An in-flight snapshot may predate the update.
    const reason = pending?.reason;
    cancel();
    setSessions(change);
    if (reason) void refresh(scope, reason);
  }

  function reset() {
    cancel();
    setSessions([]);
  }

  return { refresh, update, reset };
}
