// Copyright 2026 Tauric Research
// SPDX-License-Identifier: Apache-2.0

import { For, Show, type JSX } from "solid-js";
import { formatDateTime, formatNumber, t } from "../lib/i18n.ts";
import { type BlockNode, type InlineNode, parseMarkdown } from "../lib/markdown.ts";
import type { RunSource } from "../lib/types.ts";

type SourcesAccessor = () => Record<number, RunSource> | undefined;

function sourceHost(url: string): string {
  try {
    return new URL(url).hostname.replace(/^www\./, "");
  } catch {
    return url;
  }
}

function renderInlineList(
  nodes: InlineNode[],
  onSelectCitation?: (index: number) => void,
  getSources?: SourcesAccessor,
): JSX.Element {
  return (
    <For each={nodes}>
      {(node) => {
        switch (node.kind) {
          case "text":
            return <>{node.text}</>;
          case "strong":
            return <strong>{renderInlineList(node.children, onSelectCitation, getSources)}</strong>;
          case "em":
            return <em>{renderInlineList(node.children, onSelectCitation, getSources)}</em>;
          case "code":
            return <code>{node.text}</code>;
          case "link":
            return (
              <a href={node.href} target="_blank" rel="noopener noreferrer">
                {node.text}
              </a>
            );
          case "citation": {
            const source = () => getSources?.()?.[node.index];
            return (
              <span class="qua-cite-wrap">
                <button
                  type="button"
                  class="qua-cite"
                  onClick={() => onSelectCitation?.(node.index)}
                  aria-label={t("markdown.inspectSource", { index: formatNumber(node.index) })}
                >
                  [{formatNumber(node.index)}]
                </button>
                <Show when={source()}>
                  {(src) => (
                    <span class="qua-cite-card" role="tooltip">
                      <strong>{src().title || sourceHost(src().url)}</strong>
                      <span class="qua-muted">
                        {sourceHost(src().url)}
                        {src().as_of ? ` | ${t("sources.asOf", { date: formatDateTime(src().as_of!) })}` : ""}
                      </span>
                    </span>
                  )}
                </Show>
              </span>
            );
          }
        }
      }}
    </For>
  );
}

function renderBlock(
  block: BlockNode,
  onSelectCitation?: (index: number) => void,
  getSources?: SourcesAccessor,
  headingId?: string,
): JSX.Element {
  switch (block.kind) {
    case "heading": {
      if (block.level === 1) {
        return <h1 id={headingId}>{renderInlineList(block.children, onSelectCitation, getSources)}</h1>;
      }
      if (block.level === 2) {
        return <h2 id={headingId}>{renderInlineList(block.children, onSelectCitation, getSources)}</h2>;
      }
      if (block.level === 3) {
        return <h3 id={headingId}>{renderInlineList(block.children, onSelectCitation, getSources)}</h3>;
      }
      if (block.level === 4) {
        return <h4>{renderInlineList(block.children, onSelectCitation, getSources)}</h4>;
      }
      if (block.level === 5) {
        return <h5>{renderInlineList(block.children, onSelectCitation, getSources)}</h5>;
      }
      return <h6>{renderInlineList(block.children, onSelectCitation, getSources)}</h6>;
    }
    case "paragraph":
      return <p>{renderInlineList(block.children, onSelectCitation, getSources)}</p>;
    case "hr":
      return <hr />;
    case "code":
      return (
        <pre>
          <code data-lang={block.language}>{block.text}</code>
        </pre>
      );
    case "blockquote":
      return (
        <blockquote>
          <For each={block.blocks}>{(b) => renderBlock(b, onSelectCitation, getSources)}</For>
        </blockquote>
      );
    case "list":
      return block.ordered ? (
        <ol>
          <For each={block.items}>
            {(item) => <li>{renderInlineList(item, onSelectCitation, getSources)}</li>}
          </For>
        </ol>
      ) : (
        <ul>
          <For each={block.items}>
            {(item) => <li>{renderInlineList(item, onSelectCitation, getSources)}</li>}
          </For>
        </ul>
      );
    case "table":
      return (
        <div class="qua-table-wrap" role="region" aria-label={t("markdown.reportTable")} tabIndex={0}>
          <table class="qua-table">
            <thead>
              <tr>
                <For each={block.headers}>
                  {(h) => <th>{renderInlineList(h, onSelectCitation, getSources)}</th>}
                </For>
              </tr>
            </thead>
            <tbody>
              <For each={block.rows}>
                {(row) => (
                  <tr>
                    <For each={row}>
                      {(cell) => {
                        const [first] = cell;
                        const isDate =
                          cell.length === 1 &&
                          first.kind === "text" &&
                          /^\d{4}-\d{2}-\d{2}(?:, failed)?$/.test(first.text);
                        return (
                          <td classList={{ "qua-table-date": isDate }}>
                            {renderInlineList(cell, onSelectCitation, getSources)}
                          </td>
                        );
                      }}
                    </For>
                  </tr>
                )}
              </For>
            </tbody>
          </table>
        </div>
      );
  }
}

export function MarkdownView(props: {
  markdown: string;
  blocks?: BlockNode[];
  idPrefix?: string;
  sourcesByIndex?: Record<number, RunSource>;
  onSelectCitation?: (index: number) => void;
}): JSX.Element {
  const getSources: SourcesAccessor = () => props.sourcesByIndex;
  const blocksWithIds = () => {
    const blocks = props.blocks ?? parseMarkdown(props.markdown);
    let headingIndex = 0;
    return blocks.map((block) => {
      if (props.idPrefix && block.kind === "heading" && block.level <= 3) {
        const id = `${props.idPrefix}-h-${headingIndex++}`;
        return { block, id };
      }
      return { block, id: undefined };
    });
  };
  return (
    <div class="qua-markdown">
      <For each={blocksWithIds()}>
        {(entry) => renderBlock(entry.block, props.onSelectCitation, getSources, entry.id)}
      </For>
    </div>
  );
}
