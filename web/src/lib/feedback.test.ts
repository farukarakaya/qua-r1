// Copyright 2026 Tauric Research
// SPDX-License-Identifier: Apache-2.0

import assert from "node:assert/strict";
import test from "node:test";
import {
  confirmState,
  dismissToast,
  pushToast,
  requestConfirm,
  resolveConfirm,
  toasts,
} from "./feedback.ts";

test("pushToast caps visible toasts and dismissToast clears them", () => {
  const ids = [
    pushToast("one", "info"),
    pushToast("two", "success"),
    pushToast("three", "error"),
    pushToast("four", "info"),
    pushToast("five", "success"),
  ];
  assert.equal(toasts().length, 4);
  assert.deepEqual(
    toasts().map((item) => item.message),
    ["two", "three", "four", "five"],
  );
  for (const id of ids) {
    dismissToast(id);
  }
  assert.equal(toasts().length, 0);
});

test("requestConfirm resolves via resolveConfirm and cancels superseded prompts", async () => {
  const first = requestConfirm({
    title: "Delete A",
    message: "Confirm A?",
    confirmLabel: "Delete",
    cancelLabel: "Cancel",
    danger: true,
  });
  assert.equal(confirmState()?.title, "Delete A");

  const second = requestConfirm({
    title: "Delete B",
    message: "Confirm B?",
    confirmLabel: "Delete",
    cancelLabel: "Cancel",
  });
  assert.equal(await first, false);
  assert.equal(confirmState()?.title, "Delete B");

  resolveConfirm(true);
  assert.equal(await second, true);
  assert.equal(confirmState(), null);
});
