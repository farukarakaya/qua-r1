// Copyright 2026 Tauric Research
// SPDX-License-Identifier: Apache-2.0

import assert from "node:assert/strict";
import test from "node:test";
import { extractHeadings, parseMarkdown, sanitizeHref } from "./markdown.ts";

test("sanitizeHref allows only http and https URLs", () => {
  assert.equal(sanitizeHref("https://www.kap.org.tr/tr/Bildirim/1"), "https://www.kap.org.tr/tr/Bildirim/1");
  assert.equal(sanitizeHref("http://example.com/a"), "http://example.com/a");
  assert.equal(sanitizeHref("javascript:alert(1)"), null);
  assert.equal(sanitizeHref("data:text/html,<script>alert(1)</script>"), null);
  assert.equal(sanitizeHref("/relative/path"), null);
  assert.equal(sanitizeHref("foo/bar"), null);
  assert.equal(sanitizeHref("//evil.com"), null);
  assert.equal(sanitizeHref("\\\\evil.com"), null);
});

test("parseMarkdown handles multiplication prose, balanced link parens, H5/H6, and short tables", () => {
  const md = [
    "##### Fifth",
    "",
    "###### Sixth",
    "",
    "EBITDA * 1.5x vs EV * 2.0x and [THY](https://en.wikipedia.org/wiki/Turkish_Airlines_(THY)).",
    "",
    "| A | B |",
    "| - | - |",
    "| 1 | 2 |",
  ].join("\n");

  const blocks = parseMarkdown(md);
  assert.deepEqual(blocks[0], {
    kind: "heading",
    level: 5,
    children: [{ kind: "text", text: "Fifth" }],
  });
  assert.deepEqual(blocks[1], {
    kind: "heading",
    level: 6,
    children: [{ kind: "text", text: "Sixth" }],
  });
  assert.equal(blocks[2].kind, "paragraph");
  if (blocks[2].kind === "paragraph") {
    assert.equal(
      blocks[2].children.some((n) => n.kind === "em"),
      false,
    );
    const link = blocks[2].children.find((n) => n.kind === "link");
    assert.deepEqual(link, {
      kind: "link",
      text: "THY",
      href: "https://en.wikipedia.org/wiki/Turkish_Airlines_(THY)",
    });
  }
  assert.equal(blocks[3].kind, "table");
});

test("parseMarkdown parses headings, citations, tables, and strips unsafe links", () => {
  const md = [
    "# THYAO Summary",
    "",
    "Revenue increased **24%** YoY [1] with strong load factors [2].",
    "",
    "| Metric | Value |",
    "| --- | --- |",
    "| Margin | 18.4% |",
    "",
    "- Safe [KAP](https://www.kap.org.tr/tr/Bildirim/1)",
    "- Unsafe [Click](javascript:alert(1))",
  ].join("\n");

  const blocks = parseMarkdown(md);
  assert.equal(blocks[0].kind, "heading");
  assert.equal(blocks[1].kind, "paragraph");
  if (blocks[1].kind === "paragraph") {
    const cites = blocks[1].children.filter((n) => n.kind === "citation");
    assert.deepEqual(cites, [
      { kind: "citation", index: 1 },
      { kind: "citation", index: 2 },
    ]);
  }
  assert.equal(blocks[2].kind, "table");
  assert.equal(blocks[3].kind, "list");
  if (blocks[3].kind === "list") {
    assert.equal(blocks[3].items[0][1].kind, "link");
    assert.equal(blocks[3].items[1][1].kind, "text");
  }
});

test("extractHeadings returns H1 to H3 entries with deterministic IDs", () => {
  const blocks = parseMarkdown(
    [
      "# Executive **Summary** [1]",
      "",
      "## Margin Drivers",
      "",
      "### Fuel Costs",
      "",
      "#### Ignored H4",
    ].join("\n"),
  );
  assert.deepEqual(extractHeadings(blocks, "run-1"), [
    { id: "run-1-h-0", level: 1, text: "Executive Summary" },
    { id: "run-1-h-1", level: 2, text: "Margin Drivers" },
    { id: "run-1-h-2", level: 3, text: "Fuel Costs" },
  ]);
});

test("parseMarkdown expands comma-separated citation brackets into individual citations", () => {
  const blocks = parseMarkdown("Tenant turnover rose [139, 140] and margin held [3647, 3648].");
  assert.equal(blocks[0].kind, "paragraph");
  if (blocks[0].kind === "paragraph") {
    const cites = blocks[0].children.filter((n) => n.kind === "citation");
    assert.deepEqual(cites, [
      { kind: "citation", index: 139 },
      { kind: "citation", index: 140 },
      { kind: "citation", index: 3647 },
      { kind: "citation", index: 3648 },
    ]);
  }
});
