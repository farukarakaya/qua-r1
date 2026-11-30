// Copyright 2026 Tauric Research
// SPDX-License-Identifier: Apache-2.0

import { For, type JSX } from "solid-js";
import { formatNumber, t } from "../lib/i18n.ts";
import { type BlockNode, type InlineNode, parseMarkdown } from "../lib/markdown.ts";

function renderInlineList(
  nodes: InlineNode[],
  onSelectCitation?: (index: number) => void,
): JSX.Element {
  return (
    <For each={nodes}>
      {(node) => {
        switch (node.kind) {
          case "text":
            return <>{node.text}</>;
          case "strong":
            return <strong>{renderInlineList(node.children, onSelectCitation)}</strong>;
          case "em":
            return <em>{renderInlineList(node.children, onSelectCitation)}</em>;
          case "code":
            return <code>{node.text}</code>;
          case "link":
            return (
              <a href={node.href} target="_blank" rel="noopener noreferrer">
                {node.text}
              </a>
            );
          case "citation":
            return (
              <button
                type="button"
                class="qua-cite"
                onClick={() => onSelectCitation?.(node.index)}
                aria-label={t("markdown.inspectSource", { index: formatNumber(node.index) })}
              >
                [{formatNumber(node.index)}]
              </button>
            );
        }
      }}
    </For>
  );
}

function renderBlock(
  block: BlockNode,
  onSelectCitation?: (index: number) => void,
): JSX.Element {
  switch (block.kind) {
    case "heading": {
      if (block.level === 1) {
        return <h1>{renderInlineList(block.children, onSelectCitation)}</h1>;
      }
      if (block.level === 2) {
        return <h2>{renderInlineList(block.children, onSelectCitation)}</h2>;
      }
      if (block.level === 3) {
        return <h3>{renderInlineList(block.children, onSelectCitation)}</h3>;
      }
      if (block.level === 4) {
        return <h4>{renderInlineList(block.children, onSelectCitation)}</h4>;
      }
      if (block.level === 5) {
        return <h5>{renderInlineList(block.children, onSelectCitation)}</h5>;
      }
      return <h6>{renderInlineList(block.children, onSelectCitation)}</h6>;
    }
    case "paragraph":
      return <p>{renderInlineList(block.children, onSelectCitation)}</p>;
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
          <For each={block.blocks}>{(b) => renderBlock(b, onSelectCitation)}</For>
        </blockquote>
      );
    case "list":
      return block.ordered ? (
        <ol>
          <For each={block.items}>
            {(item) => <li>{renderInlineList(item, onSelectCitation)}</li>}
          </For>
        </ol>
      ) : (
        <ul>
          <For each={block.items}>
            {(item) => <li>{renderInlineList(item, onSelectCitation)}</li>}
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
                  {(h) => <th>{renderInlineList(h, onSelectCitation)}</th>}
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
                            {renderInlineList(cell, onSelectCitation)}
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
  onSelectCitation?: (index: number) => void;
}): JSX.Element {
  const blocks = () => parseMarkdown(props.markdown);
  return (
    <div class="qua-markdown">
      <For each={blocks()}>{(block) => renderBlock(block, props.onSelectCitation)}</For>
    </div>
  );
}
