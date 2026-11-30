// Copyright 2026 Tauric Research
// SPDX-License-Identifier: Apache-2.0

import { For, Show, createMemo } from "solid-js";
import { formatDateTime, formatNumber, phaseLabel, statusLabel, t } from "../lib/i18n.ts";
import { sanitizeHref } from "../lib/markdown.ts";
import type { HostedEventFrame, Publication, RunSource } from "../lib/types.ts";

const COMPANY_PAGE_PREFIX = "İş Yatırım | ";

function publisher(url: string): string {
  const href = sanitizeHref(url);
  if (!href) return "";
  const host = new URL(href).hostname.replace(/^www\./, "");
  return host === "kap.org.tr" ? "KAP" : host;
}

function publicationTitle(source: RunSource): string {
  if (publisher(source.url) === "KAP" && /^(PDP|KAP)\s*-\s*kap\.org\.tr$/i.test(source.title)) {
    const number = source.url.match(/\/Bildirim\/(\d+)/i)?.[1];
    return number ? t("sources.kapDisclosureNumber", { number }) : t("sources.kapDisclosure");
  }
  return source.title;
}

function formatEventLine(ev: HostedEventFrame): string {
  const d = ev.data;
  switch (ev.kind) {
    case "phase":
      return t("activity.phase", { phase: phaseLabel(String(d.label || "")) });
    case "plan":
      return t("activity.planUpdated", {
        count: formatNumber(Array.isArray(d.items) ? d.items.length : 0),
      });
    case "error":
      return t("activity.error", {
        code: String(d.code || t("activity.errorCode")),
        message: String(d.message || ""),
      });
    case "done":
      return t("activity.finished", { status: statusLabel(String(d.status || "")) });
    default:
      return ev.kind;
  }
}

function PublicationLink(props: Publication) {
  const href = () => props.url && sanitizeHref(props.url);
  return (
    <Show when={href()} fallback={<span class="qua-publication">{props.title}</span>}>
      {(url) => (
        <a class="qua-publication" href={url()} target="_blank" rel="noopener noreferrer">
          {props.title}
          <span aria-hidden="true">↗</span>
        </a>
      )}
    </Show>
  );
}

function MarketDataSources(props: { publications: Publication[] }) {
  const grouped = createMemo(() => {
    const companies: Publication[] = [];
    const other: Publication[] = [];
    for (const publication of props.publications) {
      if (publication.title.startsWith(COMPANY_PAGE_PREFIX)) {
        companies.push(publication);
      } else {
        other.push(publication);
      }
    }
    return { companies, other };
  });

  return (
    <section class="qua-publications" aria-label={t("sources.marketDataSources")}>
      <h3>{t("sources.marketData")}</h3>
      <ul class="qua-sources">
        <For each={grouped().other}>
          {(publication) => (
            <li><PublicationLink {...publication} /></li>
          )}
        </For>
        <Show when={grouped().companies.length > 0}>
          <li>
            <details>
              <summary class="qua-publication">
                <span>{t("sources.companyPages")}</span>
                <small>{formatNumber(grouped().companies.length)}</small>
              </summary>
              <ul class="qua-sources qua-company-pages">
                <For each={grouped().companies}>
                  {(company) => (
                    <li>
                      <PublicationLink
                        title={company.title.slice(COMPANY_PAGE_PREFIX.length)}
                        url={company.url}
                      />
                    </li>
                  )}
                </For>
              </ul>
            </details>
          </li>
        </Show>
      </ul>
    </section>
  );
}

export function SourcesRail(props: {
  tab: "sources" | "activity";
  onTabChange: (tab: "sources" | "activity") => void;
  sources: RunSource[];
  publications: Publication[];
  events: HostedEventFrame[];
  selectedSourceIndex: number | null;
  onSelectSource: (idx: number | null) => void;
}) {
  const count = () => props.sources.length + props.publications.length;
  const activity = createMemo(() => props.events.filter((e) => ["phase", "plan", "done", "error"].includes(e.kind)));
  const selectedSource = createMemo(
    () => props.sources.find((s) => s.index === props.selectedSourceIndex) ?? null,
  );

  return (
    <aside class="qua-evidence" aria-label={t("sources.panel")}>
      <div class="qua-rail-header">
        <h2>{t("sources.trail")}</h2>
        <div class="qua-rail-controls" role="tablist" aria-label={t("sources.tabs")}>
          <button
            type="button"
            class="qua-action"
            role="tab"
            aria-selected={props.tab === "sources"}
            onClick={() => props.onTabChange("sources")}
          >
            {t("sources.sourcesTab", { count: formatNumber(count()) })}
          </button>
          <button
            type="button"
            class="qua-action"
            role="tab"
            aria-selected={props.tab === "activity"}
            onClick={() => props.onTabChange("activity")}
          >
            {t("sources.activityTab", { count: formatNumber(activity().length) })}
          </button>
        </div>
      </div>

      <Show when={props.tab === "sources" && selectedSource()}>
        {(src) => {
          const safeUrl = () => sanitizeHref(src().url);
          return (
            <div class="qua-source-detail" aria-live="polite">
              <div class="qua-turn-header">
                <h3>
                  [{formatNumber(src().index)}] {publicationTitle(src())}
                </h3>
                <button
                  type="button"
                  class="qua-action"
                  aria-label={t("sources.closeDetails")}
                  onClick={() => props.onSelectSource(null)}
                >
                  {t("sources.close")}
                </button>
              </div>
              <Show when={src().as_of}>
                {(date) => <p class="qua-muted">{t("sources.asOf", { date: formatDateTime(date()) })}</p>}
              </Show>
              <Show
                when={safeUrl()}
                fallback={<p class="qua-muted">{src().url}</p>}
              >
                {(href) => (
                  <a
                    class="qua-action"
                    href={href()}
                    target="_blank"
                    rel="noopener noreferrer"
                  >
                    {t("sources.open")}
                  </a>
                )}
              </Show>
            </div>
          );
        }}
      </Show>

      <div class="qua-rail-body" role="region" aria-label={t("sources.results")} tabindex="0">
        <Show when={props.tab === "sources"}>
          <Show when={count() === 0}>
            <p class="qua-muted">{t("sources.empty")}</p>
          </Show>
          <Show when={props.sources.length > 0}>
            <ul class="qua-sources">
              <For each={props.sources}>
                {(src) => (
                  <li>
                    <button
                      type="button"
                      class="qua-source"
                      aria-pressed={props.selectedSourceIndex === src.index}
                      onClick={() => props.onSelectSource(src.index)}
                    >
                      <span class="qua-source-index">{formatNumber(src.index)}</span>
                      <strong>{publicationTitle(src)}</strong>
                      <small>
                        {[publisher(src.url), src.as_of && formatDateTime(src.as_of)].filter(Boolean).join(" | ")}
                      </small>
                    </button>
                  </li>
                )}
              </For>
            </ul>
          </Show>
        </Show>

        <Show when={props.tab === "sources" && props.publications.length > 0}>
          <MarketDataSources publications={props.publications} />
        </Show>

        <Show when={props.tab === "activity"}>
          <Show
            when={activity().length > 0}
            fallback={<p class="qua-muted">{t("sources.noActivity")}</p>}
          >
            <ul class="qua-activity" aria-live="polite">
              <For each={activity()}>
                {(ev) => (
                  <li>
                    <span class="qua-turn-label">#{formatNumber(ev.seq)} </span>
                    {formatEventLine(ev)}
                  </li>
                )}
              </For>
            </ul>
          </Show>
        </Show>
      </div>
    </aside>
  );
}
