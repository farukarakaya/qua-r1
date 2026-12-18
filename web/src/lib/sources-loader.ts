// Copyright 2026 Tauric Research
// SPDX-License-Identifier: Apache-2.0

import type { RunSourcesResponse } from "./types.ts";

export type TrailState = Pick<RunSourcesResponse, "sources" | "publications">;

interface SourcesTarget {
  workspaceId: string;
  runId: string;
}

export function createSourcesLoader(
  fetchSources: (
    workspaceId: string,
    runId: string,
    signal: AbortSignal,
  ) => Promise<RunSourcesResponse>,
  setTrail: (next: TrailState) => void,
  delayMs = 300,
) {
  let generation = 0;
  let target: SourcesTarget | null = null;
  let pending: AbortController | null = null;
  let timer: ReturnType<typeof globalThis.setTimeout> | null = null;
  let dirty = false;

  function clearTimer() {
    if (timer !== null) {
      globalThis.clearTimeout(timer);
      timer = null;
    }
  }

  function sameTarget(workspaceId: string, runId: string): boolean {
    return target !== null && target.workspaceId === workspaceId && target.runId === runId;
  }

  function armTimer(expectedGen: number) {
    if (timer !== null) return;
    timer = globalThis.setTimeout(() => {
      timer = null;
      if (expectedGen !== generation || target === null) return;
      void runFetch(target, expectedGen);
    }, delayMs);
  }

  async function runFetch(reqTarget: SourcesTarget, expectedGen: number): Promise<void> {
    const controller = new AbortController();
    pending = controller;
    try {
      const data = await fetchSources(reqTarget.workspaceId, reqTarget.runId, controller.signal);
      if (expectedGen === generation && pending === controller) {
        setTrail({ sources: data.sources, publications: data.publications ?? [] });
      }
    } catch {
      // Ignore aborted or transient background source fetches.
    } finally {
      if (pending === controller) {
        pending = null;
        if (dirty && expectedGen === generation && target !== null) {
          dirty = false;
          armTimer(expectedGen);
        }
      }
    }
  }

  function cancel() {
    generation += 1;
    clearTimer();
    dirty = false;
    target = null;
    const previous = pending;
    pending = null;
    previous?.abort();
  }

  function load(workspaceId: string, runId: string): Promise<void> {
    cancel();
    target = { workspaceId, runId };
    return runFetch(target, generation);
  }

  function schedule(workspaceId: string, runId: string) {
    if (!sameTarget(workspaceId, runId)) {
      cancel();
      target = { workspaceId, runId };
    }
    if (pending !== null) {
      dirty = true;
      return;
    }
    armTimer(generation);
  }

  function reset() {
    cancel();
    setTrail({ sources: [], publications: [] });
  }

  return { load, schedule, cancel, reset };
}
