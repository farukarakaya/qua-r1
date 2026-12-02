// Copyright 2026 Tauric Research
// SPDX-License-Identifier: Apache-2.0

import assert from "node:assert/strict";
import { test } from "node:test";
import { ApiError } from "./api.ts";
import { createSessionListLoader, type SessionListScope } from "./session-list.ts";
import type { SessionSummary } from "./types.ts";

function session(id: string, title = id): SessionSummary {
  return {
    id,
    title,
    created_by: "user",
    created_at: "",
    updated_at: "",
    context_version: 0,
    latest_run: null,
  };
}

function setup(initial: SessionSummary[] = []) {
  const scope = { userId: "user", workspaceId: "a" };
  let activeScope: SessionListScope | null = scope;
  let sessions = initial;
  const errors: unknown[] = [];
  const requests: {
    workspaceId: string;
    signal: AbortSignal;
    resolve: (sessions: SessionSummary[]) => void;
    reject: (error: unknown) => void;
  }[] = [];
  const loader = createSessionListLoader(
    () => activeScope,
    (workspaceId, signal) => new Promise((resolve, reject) => {
      requests.push({ workspaceId, signal, resolve, reject });
    }),
    (next) => {
      sessions = typeof next === "function" ? next(sessions) : next;
    },
    (error) => {
      errors.push(error);
    },
  );
  return {
    loader,
    scope,
    requests,
    errors,
    sessions: () => sessions,
    switchScope(next: SessionListScope | null) {
      activeScope = next;
    },
  };
}

test("polls do not overlap, and completion supersedes a pending poll", async () => {
  const { loader, scope, requests, sessions } = setup();
  const old = loader.refresh(scope, "poll");
  await loader.refresh(scope, "poll");
  assert.equal(requests.length, 1);

  const latest = loader.refresh(scope, "completed");
  assert.equal(requests[0].signal.aborted, true);
  requests[1].resolve([session("new")]);
  await latest;
  requests[0].resolve([session("old")]);
  await old;

  assert.deepEqual(sessions(), [session("new")]);
});

test("an old workspace's 401 is ignored after switching workspaces", async () => {
  const { loader, scope, requests, errors, sessions, switchScope } = setup([session("old")]);
  const old = loader.refresh(scope, "poll");
  const next = { userId: scope.userId, workspaceId: "b" };
  switchScope(next);
  loader.reset();
  assert.deepEqual(sessions(), []);
  const latest = loader.refresh(next, "load");
  assert.equal(requests[0].signal.aborted, true);
  assert.equal(requests[1].workspaceId, "b");
  requests[0].reject(new ApiError(401, "unauthorized", "Expired"));
  await old;
  assert.deepEqual(errors, []);
  requests[1].resolve([session("current")]);
  await latest;
  assert.deepEqual(sessions(), [session("current")]);
});

test("a pending snapshot cannot undo a rename or restore a deleted session", async () => {
  const renamed = session("one", "New title");
  const { loader, scope, requests, sessions } = setup([session("one"), session("two")]);
  const first = loader.refresh(scope, "poll");
  loader.update(scope, (prev) => prev.map((row) => row.id === renamed.id ? renamed : row));
  assert.equal(requests[0].signal.aborted, true);
  loader.update(scope, (prev) => prev.filter((row) => row.id !== "two"));
  assert.equal(requests[1].signal.aborted, true);
  assert.equal(requests.length, 3);
  assert.deepEqual(sessions(), [renamed]);

  requests[2].resolve([renamed]);
  requests[1].resolve([renamed, session("two")]);
  requests[0].resolve([session("one"), session("two")]);
  await first;
  assert.deepEqual(sessions(), [renamed]);
});
