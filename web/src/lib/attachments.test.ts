// Copyright 2026 Tauric Research
// SPDX-License-Identifier: Apache-2.0

import assert from "node:assert/strict";
import test from "node:test";
import {
  MAX_ATTACHMENT_BYTES,
  MAX_TEXT_ATTACHMENT_BYTES,
  validateFilesForUpload,
} from "./attachments.ts";

test("validateFilesForUpload accepts supported image, PDF, and text files within limits", () => {
  const files = [
    { name: "chart.png", size: 2048, type: "image/png" },
    { name: "filing.pdf", size: MAX_ATTACHMENT_BYTES, type: "application/pdf" },
    { name: "ratios.csv", size: MAX_TEXT_ATTACHMENT_BYTES, type: "text/csv" },
  ];
  const res = validateFilesForUpload(files, 2);
  assert.equal(res.error, null);
  assert.equal(res.valid.length, 3);
});

test("validateFilesForUpload rejects count limit, empty, unsupported, and oversized files", () => {
  assert.deepEqual(
    validateFilesForUpload([{ name: "a.pdf", size: 100, type: "application/pdf" }], 5).error,
    { code: "limit" },
  );
  assert.deepEqual(
    validateFilesForUpload([{ name: "empty.txt", size: 0, type: "text/plain" }], 0).error,
    { code: "empty", filename: "empty.txt" },
  );
  assert.deepEqual(
    validateFilesForUpload([{ name: "archive.zip", size: 100, type: "application/zip" }], 0).error,
    { code: "unsupported", filename: "archive.zip" },
  );
  assert.deepEqual(
    validateFilesForUpload(
      [{ name: "notes.md", size: MAX_TEXT_ATTACHMENT_BYTES + 1, type: "text/markdown" }],
      0,
    ).error,
    { code: "too_large", filename: "notes.md", maxLabel: "512 KB" },
  );
  assert.deepEqual(
    validateFilesForUpload(
      [{ name: "big.pdf", size: MAX_ATTACHMENT_BYTES + 1, type: "application/pdf" }],
      0,
    ).error,
    { code: "too_large", filename: "big.pdf", maxLabel: "10 MB" },
  );
});
