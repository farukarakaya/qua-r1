// Copyright 2026 Tauric Research
// SPDX-License-Identifier: Apache-2.0

import assert from "node:assert/strict";
import test from "node:test";
import { ApiError, answerRun, parseErrorResponse, parseSseFrames, renameSession, setCsrfToken, streamRunEvents } from "./api.ts";

test("answerRun sends a scoped reply with CSRF and preserves stale-question errors", async () => {
  const original = globalThis.fetch;
  setCsrfToken("right-token");
  const answers = [{ id: "0", answer: "In real terms" }];
  globalThis.fetch = async (input, init) => {
    assert.equal(input, "/api/v1/workspaces/workspace/runs/run/answer");
    assert.equal(init?.method, "POST");
    assert.equal(new Headers(init?.headers).get("X-CSRF-Token"), "right-token");
    assert.deepEqual(JSON.parse(String(init?.body)), { request_id: "question", answers });
    return Response.json(
      { detail: { code: "clarification_closed", message: "This question is no longer open." } },
      { status: 409 },
    );
  };
  try {
    await assert.rejects(answerRun("workspace", "run", "question", answers), {
      status: 409,
      code: "clarification_closed",
    });
  } finally {
    globalThis.fetch = original;
    setCsrfToken("");
  }
});

test("renameSession patches the session title with CSRF", async () => {
  const original = globalThis.fetch;
  setCsrfToken("rename-token");
  globalThis.fetch = async (input, init) => {
    assert.equal(input, "/api/v1/workspaces/ws-1/sessions/s-1");
    assert.equal(init?.method, "PATCH");
    const headers = new Headers(init?.headers);
    assert.equal(headers.get("X-CSRF-Token"), "rename-token");
    assert.equal(headers.get("Content-Type"), "application/json");
    assert.deepEqual(JSON.parse(String(init?.body)), { title: "THYAO thesis" });
    return Response.json({
      session: { id: "s-1", workspace_id: "ws-1", title: "THYAO thesis" },
    });
  };
  try {
    const session = await renameSession("ws-1", "s-1", "THYAO thesis");
    assert.equal(session.title, "THYAO thesis");
  } finally {
    globalThis.fetch = original;
    setCsrfToken("");
  }
});

test("parseSseFrames parses multi-chunk frames and skips keepalive comments", () => {
  const first = parseSseFrames(': ping\n\nid: 1\nevent: phase\ndata: {"label":"gathering_sources"}\n\nid: 2\nev');
  assert.equal(first.frames.length, 1);
  assert.equal(first.frames[0].seq, 1);
  assert.equal(first.frames[0].kind, "phase");
  assert.deepEqual(first.frames[0].data, { label: "gathering_sources" });

  const second = parseSseFrames(
    `${first.remainder}ent: done\ndata: {"status":"completed","report_available":true}\n\n`,
  );
  assert.equal(second.frames.length, 1);
  assert.equal(second.frames[0].seq, 2);
  assert.equal(second.frames[0].kind, "done");
  assert.equal(second.remainder, "");
});

test("parseErrorResponse extracts structured FastAPI error code and message", async () => {
  const res = new Response(
    JSON.stringify({ detail: { code: "cursor_expired", message: "Reload run snapshot." } }),
    { status: 410, headers: { "Content-Type": "application/json" } },
  );
  const err = await parseErrorResponse(res);
  assert.ok(err instanceof ApiError);
  assert.equal(err.status, 410);
  assert.equal(err.code, "cursor_expired");
  assert.equal(err.message, "Reload run snapshot.");

  const validationRes = new Response(
    JSON.stringify({ detail: [{ loc: ["body", "question"], msg: "Field required" }] }),
    { status: 422, headers: { "Content-Type": "application/json" } },
  );
  const validationErr = await parseErrorResponse(validationRes);
  assert.equal(validationErr.status, 422);
  assert.match(validationErr.message, /body\.question: Field required|Field required/);
});

test("archived activity replays once even if the terminal event was pruned", async () => {
  const original = globalThis.fetch;
  let requests = 0;
  globalThis.fetch = async () => {
    requests += 1;
    assert.equal(requests, 1);
    return new Response(
      'id: 3\nevent: done\ndata: {"status":""}\n\n' +
        'id: 4\nevent: phase\ndata: {"label":"drafting_report"}\n\n',
    );
  };
  try {
    const events: number[] = [];
    await streamRunEvents({
      workspaceId: "workspace",
      runId: "run",
      signal: new AbortController().signal,
      replayOnly: true,
      onEvent: (event) => events.push(event.seq),
      onFatalError: (error) => assert.fail(error.message),
    });
    assert.deepEqual(events, [4]);
    assert.equal(requests, 1);
  } finally {
    globalThis.fetch = original;
  }
});

test("streamRunEvents synthesizes done when a completed live stream closes early", async () => {
  const original = globalThis.fetch;
  let sseCalls = 0;
  let runLookups = 0;
  globalThis.fetch = async (input) => {
    const url = String(input);
    if (url.includes("/events")) {
      sseCalls += 1;
      return new Response('id: 8\nevent: phase\ndata: {"label":"drafting_report"}\n\n');
    }
    if (url.endsWith("/workspaces/workspace/runs/run")) {
      runLookups += 1;
      return new Response(
        JSON.stringify({
          run: {
            run_id: "run",
            session_id: "sess",
            turn_index: 0,
            status: "completed",
            mode: "auto",
            model_profile: "gpt",
            question: "Q",
            cursor: 9,
            error_code: null,
            error_message: null,
            tokens_used: 100,
            created_at: "2026-11-27T00:00:00Z",
            started_at: "2026-11-27T00:00:01Z",
            completed_at: "2026-11-27T00:00:02Z",
          },
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    throw new Error(`Unexpected fetch URL: ${url}`);
  };
  try {
    const seen: Array<{ kind: string; seq: number; status?: string }> = [];
    await streamRunEvents({
      workspaceId: "workspace",
      runId: "run",
      signal: new AbortController().signal,
      replayOnly: false,
      onEvent: (event) =>
        seen.push({
          kind: event.kind,
          seq: event.seq,
          status:
            event.kind === "done" && typeof event.data.status === "string"
              ? event.data.status
              : undefined,
        }),
      onFatalError: (error) => assert.fail(error.message),
    });
    assert.equal(sseCalls, 1);
    assert.equal(runLookups, 1);
    assert.deepEqual(seen, [
      { kind: "phase", seq: 8, status: undefined },
      { kind: "done", seq: 9, status: "completed" },
    ]);
  } finally {
    globalThis.fetch = original;
  }
});
