// Copyright 2026 Tauric Research
// SPDX-License-Identifier: Apache-2.0

import assert from "node:assert/strict";
import test from "node:test";
import { parseRoute, routeToPath } from "./router.ts";

test("parseRoute and routeToPath handle home, invite, workspace, session, and settings routes", () => {
  assert.deepEqual(parseRoute("/"), { kind: "home" });
  assert.equal(routeToPath({ kind: "home" }), "/");

  assert.deepEqual(parseRoute("/invite/tok%201/"), { kind: "invite", token: "tok 1" });
  assert.equal(routeToPath({ kind: "invite", token: "tok 1" }), "/invite/tok%201");

  assert.deepEqual(parseRoute("/w/ws-123/"), { kind: "workspace", workspaceId: "ws-123" });
  assert.equal(routeToPath({ kind: "workspace", workspaceId: "ws-123" }), "/w/ws-123");

  assert.deepEqual(parseRoute("/w/ws-123/sessions/sess-456"), {
    kind: "session",
    workspaceId: "ws-123",
    sessionId: "sess-456",
  });
  assert.equal(
    routeToPath({ kind: "session", workspaceId: "ws-123", sessionId: "sess-456" }),
    "/w/ws-123/sessions/sess-456",
  );

  assert.deepEqual(parseRoute("/w/ws-123/settings"), {
    kind: "settings",
    workspaceId: "ws-123",
  });
  assert.equal(routeToPath({ kind: "settings", workspaceId: "ws-123" }), "/w/ws-123/settings");

  assert.deepEqual(parseRoute("/privacy"), { kind: "legal", page: "privacy" });
  assert.equal(routeToPath({ kind: "legal", page: "privacy" }), "/privacy");

  assert.deepEqual(parseRoute("/terms/"), { kind: "legal", page: "terms" });
  assert.equal(routeToPath({ kind: "legal", page: "terms" }), "/terms");

  assert.deepEqual(parseRoute("/disclaimer"), { kind: "legal", page: "disclaimer" });
  assert.equal(routeToPath({ kind: "legal", page: "disclaimer" }), "/disclaimer");

  assert.deepEqual(parseRoute("/w/%ZZ"), { kind: "home" });
  assert.deepEqual(parseRoute("/invite/%ZZ"), { kind: "home" });
});
