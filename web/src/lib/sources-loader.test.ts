// Copyright 2026 Tauric Research
// SPDX-License-Identifier: Apache-2.0

import assert from "node:assert/strict";
import { test } from "node:test";
import { createSourcesLoader, type TrailState } from "./sources-loader.ts";
import type { RunSource, RunSourcesResponse } from "./types.ts";

function source(index: number): RunSource {
  return {
    index,
    url: `https://example.com/${index}`,
    title: `Source ${index}`,
    as_of: null,
    evidence_id: null,
    first_run_id: "run-1",
  };
}

function response(...indices: number[]): RunSourcesResponse {
  return {
    sources: indices.map(source),
    publications: [],
  };
}

function setup(delayMs = 20) {
  let trail: TrailState = { sources: [], publications: [] };
  const updates: TrailState[] = [];
  const requests: {
    workspaceId: string;
    runId: string;
    signal: AbortSignal;
    resolve: (res: RunSourcesResponse) => void;
    reject: (err: unknown) => void;
  }[] = [];

  const loader = createSourcesLoader(
    (workspaceId, runId, signal) =>
      new Promise((resolve, reject) => {
        requests.push({ workspaceId, runId, signal, resolve, reject });
      }),
    (next) => {
      trail = next;
      updates.push(next);
    },
    delayMs,
  );

  return {
    loader,
    requests,
    updates,
    trail: () => trail,
  };
}

function wait(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

test("coalesces bursts of live source events into a single request", async () => {
  const { loader, requests, trail } = setup(15);
  for (let i = 0; i < 50; i += 1) {
    loader.schedule("ws-1", "run-1");
  }
  assert.equal(requests.length, 0);

  await wait(30);
  assert.equal(requests.length, 1);
  assert.equal(requests[0].workspaceId, "ws-1");
  assert.equal(requests[0].runId, "run-1");

  requests[0].resolve(response(1, 2, 3));
  await wait(0);
  assert.deepEqual(trail().sources.map((s) => s.index), [1, 2, 3]);
});

test("in-flight load applies its result instead of starving, then schedules one trailing refresh", async () => {
  const { loader, requests, trail } = setup(15);
  const initial = loader.load("ws-1", "run-1");
  assert.equal(requests.length, 1);

  for (let i = 0; i < 20; i += 1) {
    loader.schedule("ws-1", "run-1");
  }
  assert.equal(requests.length, 1);
  assert.equal(requests[0].signal.aborted, false);

  requests[0].resolve(response(1));
  await initial;
  assert.deepEqual(trail().sources.map((s) => s.index), [1]);

  await wait(30);
  assert.equal(requests.length, 2);
  requests[1].resolve(response(1, 2));
  await wait(0);
  assert.deepEqual(trail().sources.map((s) => s.index), [1, 2]);
});

test("immediate load supersedes an in-flight live refresh and pending timer", async () => {
  const { loader, requests, trail } = setup(15);
  loader.schedule("ws-1", "run-1");
  await wait(30);
  assert.equal(requests.length, 1);

  const finalLoad = loader.load("ws-1", "run-1");
  assert.equal(requests[0].signal.aborted, true);
  assert.equal(requests.length, 2);

  requests[1].resolve(response(1, 2));
  await finalLoad;
  requests[0].resolve(response(1));
  await wait(30);

  assert.equal(requests.length, 2);
  assert.deepEqual(trail().sources.map((s) => s.index), [1, 2]);
});

test("reset cancels pending timers, aborts in-flight requests, and clears the trail", async () => {
  const { loader, requests, trail } = setup(15);
  const req = loader.load("ws-1", "run-1");
  loader.schedule("ws-1", "run-1");
  assert.equal(requests.length, 1);

  loader.reset();
  assert.equal(requests[0].signal.aborted, true);
  assert.deepEqual(trail(), { sources: [], publications: [] });

  requests[0].resolve(response(1));
  await req;
  await wait(30);

  assert.equal(requests.length, 1);
  assert.deepEqual(trail(), { sources: [], publications: [] });
});

test("switching to a follow-up run cancels the previous run's pending fetch", async () => {
  const { loader, requests, trail } = setup(15);
  const first = loader.load("ws-1", "run-1");
  loader.schedule("ws-1", "run-2");
  assert.equal(requests[0].signal.aborted, true);

  requests[0].resolve(response(1));
  await first;
  await wait(30);

  assert.equal(requests.length, 2);
  assert.equal(requests[1].runId, "run-2");
  requests[1].resolve(response(1, 2));
  await wait(0);
  assert.deepEqual(trail().sources.map((s) => s.index), [1, 2]);
});
