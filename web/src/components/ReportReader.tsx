// Copyright 2026 Tauric Research
// SPDX-License-Identifier: Apache-2.0

import { For, Show, createEffect, createMemo, createSignal, onCleanup } from "solid-js";
import { pushToast } from "../lib/feedback.ts";
import { formatDateTime, formatNumber, t } from "../lib/i18n.ts";
import { extractHeadings, parseMarkdown } from "../lib/markdown.ts";
import type { ReportPayload, ReportSummary, RunSource } from "../lib/types.ts";
import { AlertIcon, CopyIcon, ShareIcon } from "./Icons.tsx";
import { MarkdownView } from "./MarkdownView.tsx";

function formatReportDetails(report: ReportPayload): string {
  const model = t("session.model", { model: report.model || t("session.hostedModel") });
  if (report.elapsed_s == null) return model;
  return `${model} | ${t("session.elapsed", { seconds: formatNumber(report.elapsed_s) })}`;
}

function hasVerdictSummary(summary: ReportSummary | null | undefined): summary is ReportSummary {
  return !!summary && Boolean(summary.ticker || summary.rating || summary.confidence || summary.price || summary.as_of);
}

export function ReportReader(props: {
  report: ReportPayload;
  sourcesByIndex: Record<number, RunSource>;
  onDownloadMarkdown: () => void;
  onSelectCitation: (index: number) => void;
}) {
  const idPrefix = () => `rep-${props.report.run_id.slice(0, 8)}`;
  const blocks = createMemo(() => parseMarkdown(props.report.body_markdown));
  const headings = createMemo(() => extractHeadings(blocks(), idPrefix()));
  const [activeHeadingId, setActiveHeadingId] = createSignal<string | null>(null);

  createEffect(() => {
    const items = headings();
    if (items.length < 2 || typeof IntersectionObserver === "undefined") {
      setActiveHeadingId(null);
      return;
    }
    setActiveHeadingId(items[0].id);
    const elements = items
      .map((item) => document.getElementById(item.id))
      .filter((el): el is HTMLElement => el !== null);
    if (elements.length === 0) return;

    const observer = new IntersectionObserver(
      (entries) => {
        const visible = entries
          .filter((entry) => entry.isIntersecting)
          .sort((a, b) => a.boundingClientRect.top - b.boundingClientRect.top);
        if (visible.length > 0) {
          setActiveHeadingId(visible[0].target.id);
        }
      },
      { rootMargin: "0px 0px -65% 0px", threshold: 0 },
    );
    for (const el of elements) observer.observe(el);
    onCleanup(() => observer.disconnect());
  });

  async function copyMarkdown() {
    try {
      await navigator.clipboard.writeText(props.report.body_markdown);
      pushToast(t("toast.copied"), "success");
    } catch {
      pushToast(t("report.copyFailed"), "error");
    }
  }

  async function copyShareLink() {
    try {
      await navigator.clipboard.writeText(window.location.href);
      pushToast(t("toast.linkCopied"), "success");
    } catch {
      pushToast(t("report.copyFailed"), "error");
    }
  }

  return (
    <div class="qua-report-reader">
      <Show when={props.report.model === "stub-bist-1"}>
        <div class="qua-demo-banner" role="alert">
          <div class="qua-demo-banner-title">
            <AlertIcon />
            <strong>{t("report.demoTitle")}</strong>
          </div>
          <p>{t("session.demoReport")}</p>
        </div>
      </Show>

      <Show when={hasVerdictSummary(props.report.summary) ? props.report.summary : null}>
        {(summary) => (
          <section class="qua-verdict-header" aria-label={t("report.verdict")}>
            <Show when={summary().ticker}>
              {(val) => (
                <div class="qua-verdict-item">
                  <span class="qua-verdict-label">{t("report.ticker")}</span>
                  <strong class="qua-verdict-value">{val()}</strong>
                </div>
              )}
            </Show>
            <Show when={summary().rating}>
              {(val) => (
                <div class="qua-verdict-item">
                  <span class="qua-verdict-label">{t("report.rating")}</span>
                  <strong class="qua-verdict-value qua-verdict-rating">{val()}</strong>
                </div>
              )}
            </Show>
            <Show when={summary().confidence}>
              {(val) => (
                <div class="qua-verdict-item">
                  <span class="qua-verdict-label">{t("report.confidence")}</span>
                  <strong class="qua-verdict-value">{val()}</strong>
                </div>
              )}
            </Show>
            <Show when={summary().price}>
              {(val) => (
                <div class="qua-verdict-item">
                  <span class="qua-verdict-label">{t("report.price")}</span>
                  <strong class="qua-verdict-value">{val()}</strong>
                </div>
              )}
            </Show>
            <Show when={summary().as_of}>
              {(val) => (
                <div class="qua-verdict-item">
                  <span class="qua-verdict-label">{t("report.asOf")}</span>
                  <strong class="qua-verdict-value">{formatDateTime(val())}</strong>
                </div>
              )}
            </Show>
          </section>
        )}
      </Show>

      <div class="qua-report-toolbar">
        <span class="qua-muted">{formatReportDetails(props.report)}</span>
        <div class="qua-composer-actions">
          <button type="button" class="qua-action" onClick={() => void copyMarkdown()}>
            <span class="qua-btn-icon" aria-hidden="true">
              <CopyIcon />
            </span>
            <span>{t("report.copy")}</span>
          </button>
          <button
            type="button"
            class="qua-action"
            title={t("report.shareHint")}
            onClick={() => void copyShareLink()}
          >
            <span class="qua-btn-icon" aria-hidden="true">
              <ShareIcon />
            </span>
            <span>{t("report.share")}</span>
          </button>
          <button type="button" class="qua-action" onClick={props.onDownloadMarkdown}>
            {t("session.download")}
          </button>
        </div>
      </div>

      <Show when={headings().length >= 2}>
        <nav class="qua-outline" aria-label={t("report.outline")}>
          <span class="qua-outline-label">{t("report.outline")}</span>
          <div class="qua-outline-list">
            <For each={headings()}>
              {(item) => (
                <button
                  type="button"
                  class="qua-outline-item"
                  classList={{
                    "qua-outline-active": activeHeadingId() === item.id,
                    "qua-outline-nested": item.level === 3,
                  }}
                  aria-current={activeHeadingId() === item.id ? "location" : undefined}
                  onClick={() => {
                    setActiveHeadingId(item.id);
                    document.getElementById(item.id)?.scrollIntoView({ behavior: "smooth" });
                  }}
                >
                  {item.text}
                </button>
              )}
            </For>
          </div>
        </nav>
      </Show>

      <MarkdownView
        markdown={props.report.body_markdown}
        blocks={blocks()}
        idPrefix={idPrefix()}
        sourcesByIndex={props.sourcesByIndex}
        onSelectCitation={props.onSelectCitation}
      />

      <footer class="qua-report-disclaimer">{t("report.disclaimer")}</footer>
    </div>
  );
}
