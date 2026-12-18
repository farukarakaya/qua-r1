// Copyright 2026 Tauric Research
// SPDX-License-Identifier: Apache-2.0

export type InlineNode =
  | { kind: "text"; text: string }
  | { kind: "strong"; children: InlineNode[] }
  | { kind: "em"; children: InlineNode[] }
  | { kind: "code"; text: string }
  | { kind: "link"; text: string; href: string }
  | { kind: "citation"; index: number };

export type BlockNode =
  | { kind: "heading"; level: 1 | 2 | 3 | 4 | 5 | 6; children: InlineNode[] }
  | { kind: "paragraph"; children: InlineNode[] }
  | { kind: "list"; ordered: boolean; items: InlineNode[][] }
  | { kind: "blockquote"; blocks: BlockNode[] }
  | { kind: "code"; language: string; text: string }
  | { kind: "table"; headers: InlineNode[][]; rows: InlineNode[][][] }
  | { kind: "hr" };

export function sanitizeHref(raw: string): string | null {
  const trimmed = raw.trim();
  if (!trimmed) {
    return null;
  }
  try {
    const parsed = new URL(trimmed);
    if (parsed.protocol === "https:" || parsed.protocol === "http:") {
      return parsed.toString();
    }
    return null;
  } catch {
    return null;
  }
}

const TOKEN_RE =
  /(\*\*[^*]+\*\*|\*(?!\s)[^*]+(?<!\s)\*|`[^`]+`|\[[^\]]+\]\((?:[^()\s]+|\([^()\s]*\))+\)|\[(\d+(?:\s*,\s*\d+)*)\](?!\())/;

export function parseInlines(input: string): InlineNode[] {
  const nodes: InlineNode[] = [];
  let rest = input;
  while (rest.length > 0) {
    const m = TOKEN_RE.exec(rest);
    if (!m || m.index === undefined) {
      nodes.push({ kind: "text", text: rest });
      break;
    }
    if (m.index > 0) {
      nodes.push({ kind: "text", text: rest.slice(0, m.index) });
    }
    const token = m[0];
    if (token.startsWith("**") && token.endsWith("**")) {
      nodes.push({ kind: "strong", children: parseInlines(token.slice(2, -2)) });
    } else if (token.startsWith("*") && token.endsWith("*")) {
      nodes.push({ kind: "em", children: parseInlines(token.slice(1, -1)) });
    } else if (token.startsWith("`") && token.endsWith("`")) {
      nodes.push({ kind: "code", text: token.slice(1, -1) });
    } else if (token.startsWith("[") && token.includes("](")) {
      const split = token.indexOf("](");
      const label = token.slice(1, split);
      const url = token.slice(split + 2, -1);
      const safe = sanitizeHref(url);
      if (safe) {
        nodes.push({ kind: "link", text: label, href: safe });
      } else {
        nodes.push({ kind: "text", text: label });
      }
    } else if (m[2]) {
      const indices = m[2].split(",").map((part) => Number.parseInt(part.trim(), 10));
      if (indices.every((idx) => Number.isFinite(idx) && idx > 0)) {
        for (const index of indices) {
          nodes.push({ kind: "citation", index });
        }
      } else {
        nodes.push({ kind: "text", text: token });
      }
    } else {
      nodes.push({ kind: "text", text: token });
    }
    rest = rest.slice(m.index + token.length);
  }
  return nodes;
}

function splitTableRow(line: string): string[] {
  const trimmed = line.trim().replace(/^\|/, "").replace(/\|$/, "");
  return trimmed.split("|").map((cell) => cell.trim());
}

function isTableSeparator(line: string): boolean {
  const trimmed = line.trim();
  if (!trimmed.includes("|")) {
    return false;
  }
  const cells = splitTableRow(trimmed);
  return cells.length > 0 && cells.every((c) => /^:?-{1,}:?$/.test(c));
}

function isBlockStarter(line: string): boolean {
  return (
    line.trim() === "" ||
    /^#{1,6}\s+/.test(line) ||
    /^```/.test(line.trim()) ||
    /^([-*_])\1{2,}$/.test(line.trim()) ||
    /^>\s?/.test(line) ||
    /^\s*[-*]\s+/.test(line) ||
    /^\s*\d+\.\s+/.test(line)
  );
}

export function parseMarkdown(markdown: string): BlockNode[] {
  const lines = markdown.replace(/\r\n?/g, "\n").split("\n");
  const blocks: BlockNode[] = [];
  let i = 0;

  while (i < lines.length) {
    const raw = lines[i];
    const trimmed = raw.trim();

    if (trimmed === "") {
      i += 1;
      continue;
    }

    if (trimmed.startsWith("```")) {
      const language = trimmed.slice(3).trim();
      const codeLines: string[] = [];
      i += 1;
      while (i < lines.length && !lines[i].trim().startsWith("```")) {
        codeLines.push(lines[i]);
        i += 1;
      }
      if (i < lines.length) {
        i += 1;
      }
      blocks.push({ kind: "code", language, text: codeLines.join("\n") });
      continue;
    }

    const headingMatch = /^(#{1,6})\s+(.*)$/.exec(trimmed);
    if (headingMatch) {
      const level = headingMatch[1].length as 1 | 2 | 3 | 4 | 5 | 6;
      blocks.push({ kind: "heading", level, children: parseInlines(headingMatch[2].trim()) });
      i += 1;
      continue;
    }

    if (/^([-*_])\1{2,}$/.test(trimmed)) {
      blocks.push({ kind: "hr" });
      i += 1;
      continue;
    }

    if (raw.includes("|") && i + 1 < lines.length && isTableSeparator(lines[i + 1])) {
      const headers = splitTableRow(raw).map((c) => parseInlines(c));
      i += 2;
      const rows: InlineNode[][][] = [];
      while (i < lines.length && lines[i].includes("|") && lines[i].trim() !== "") {
        rows.push(splitTableRow(lines[i]).map((c) => parseInlines(c)));
        i += 1;
      }
      blocks.push({ kind: "table", headers, rows });
      continue;
    }

    if (/^>\s?/.test(trimmed)) {
      const quoteLines: string[] = [];
      while (i < lines.length && /^>\s?/.test(lines[i].trim())) {
        quoteLines.push(lines[i].trim().replace(/^>\s?/, ""));
        i += 1;
      }
      blocks.push({ kind: "blockquote", blocks: parseMarkdown(quoteLines.join("\n")) });
      continue;
    }

    if (/^\s*[-*]\s+/.test(raw)) {
      const items: InlineNode[][] = [];
      while (i < lines.length && /^\s*[-*]\s+/.test(lines[i])) {
        items.push(parseInlines(lines[i].replace(/^\s*[-*]\s+/, "")));
        i += 1;
      }
      blocks.push({ kind: "list", ordered: false, items });
      continue;
    }

    if (/^\s*\d+\.\s+/.test(raw)) {
      const items: InlineNode[][] = [];
      while (i < lines.length && /^\s*\d+\.\s+/.test(lines[i])) {
        items.push(parseInlines(lines[i].replace(/^\s*\d+\.\s+/, "")));
        i += 1;
      }
      blocks.push({ kind: "list", ordered: true, items });
      continue;
    }

    const paraLines: string[] = [trimmed];
    i += 1;
    while (i < lines.length && !isBlockStarter(lines[i])) {
      if (lines[i].includes("|") && i + 1 < lines.length && isTableSeparator(lines[i + 1])) {
        break;
      }
      paraLines.push(lines[i].trim());
      i += 1;
    }
    blocks.push({ kind: "paragraph", children: parseInlines(paraLines.join(" ")) });
  }

  return blocks;
}

export interface OutlineHeading {
  id: string;
  level: 1 | 2 | 3;
  text: string;
}

function flattenInlineText(nodes: readonly InlineNode[]): string {
  return nodes
    .map((node) => {
      switch (node.kind) {
        case "text":
        case "code":
        case "link":
          return node.text;
        case "strong":
        case "em":
          return flattenInlineText(node.children);
        case "citation":
          return "";
      }
    })
    .join("")
    .trim();
}

export function extractHeadings(blocks: readonly BlockNode[], idPrefix: string): OutlineHeading[] {
  const headings: OutlineHeading[] = [];
  let index = 0;
  for (const block of blocks) {
    if (block.kind === "heading" && block.level <= 3) {
      const text = flattenInlineText(block.children);
      if (text) {
        headings.push({
          id: `${idPrefix}-h-${index}`,
          level: block.level as 1 | 2 | 3,
          text,
        });
      }
      index += 1;
    }
  }
  return headings;
}
