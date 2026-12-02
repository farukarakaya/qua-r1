# Qua stock research wiki

> **Historical design.** This describes the original Stock Wiki proposal. See the
> [hosted BIST research manual](../../MANUAL.md#hosted-bist-research) for the current
> dossier, cache, and Catalyst Radar.

**High-level design proposal**

Qua should be able to answer “What changed at THYAO?” and “Which BIST companies reported a material margin change?” from the same body of evidence. The proposed server keeps dated facts, news events and short cited briefs across research sessions. It checks upstream sources only when the requested coverage is missing or too old. A later news crawler and periodic data fetcher can keep this same store current between questions.

## What an analyst gets

| Request | What Qua returns |
| --- | --- |
| Give me the quick read on THYAO | A company brief with its reporting period, recent developments, uncertainties and original sources. Sections show when their inputs were last checked. |
| What changed since my last scan? | New events and revised observations since that scan, including a correction to an older period. Several articles covering one filing appear together. |
| Which BIST 100 companies improved operating margin? | A ranked comparison for a specified period and comparison basis, with the index membership date, coverage counts, exclusions and source evidence for each result. |
| What does a macro development mean for these companies? | A dated macro or sector brief and links to affected companies. The cited release, a company's reported exposure and Qua's interpretation are distinguishable. |

## Server architecture

Keep the first version inside the hosted Qua SaaS backend (PostgreSQL + DBOS; no local CLI/TUI SQLite mirror for now). Stage 1 is agent-tool-first with read-only API endpoints; dedicated company brief and market scan pages in `web/` follow once Stage 1 and 2 data is flowing. PostgreSQL separates a shared global market layer in the `wiki` schema (read-only for `qua_api`, read/write for `qua_worker`) from workspace-private overlays in the `qua` schema under existing workspace RLS. Background refreshes, brief generation, and future crawlers run on dedicated DBOS priority queues (`qua_wiki_refresh`, `qua_wiki_briefs`, `qua_wiki_crawl`) isolated from `qua_research`. [Explore the architecture diagram](stock-wiki-architecture.html) | [Technical specification](stock-wiki-spec.md)

| Component | Responsibility |
| --- | --- |
| Wiki query service | Resolve the subject and access scope. Read a brief, answer a structured scan, or list changes since a saved scan or analyst review checkpoint using `commit_seq` watermarks. Determine which sources and periods the question needs. |
| Refresh coordinator | Check coverage against cadence-aware freshness rules. Reuse a sufficiently recent successful check or coalesce concurrent single-company source refreshes behind one bounded single-flight fetch; enqueue background DBOS refreshes when scans hit more than 5 stale tickers. |
| Source adapters and ingestion | Use approved providers (IstFin for KAP disclosures and daily valuation ratios; `borsapy` for XU100 constituents, quarterly statements, and TRY daily prices) tagged with `reuse_policy`. Commit accepted changes, `commit_seq` watermark, and covered range together. |
| Versioned wiki store | Hold `wiki` global entities, source revisions, observations, events, coverage, and typed brief sections, alongside `qua` workspace overlays (saved scans, scan runs, analyst checkpoints, workspace notes). |
| Brief writer | Rebuild deterministic `key_metrics` with zero LLM calls and refresh affected LLM sections (`overview`, `latest_earnings`, `recent_developments`, `risks_and_uncertainties`) asynchronously on a platform/operator budget. Publish only if inputs match the pending `basis_hash`. |
| Future feed workers | A news crawler follows publications and corrections using two-tier linking (deterministic IDs/URLs/hashes first, optional LLM clustering second). A periodic fetcher polls data series and filings through the same ingestion rules. |

Hosted Qua already stores tool evidence and source references within a session and freezes citations with the final report. The wiki adds durable identities across sessions. A wiki read produces an ordinary research tool result with provenance, while approved IstFin and `borsapy` tools also write through into the shared `wiki` layer when run in hosted mode. The run records the wiki revision and its original source references (`wiki_source_revision_id`, `revision_tag`) in `qua.session_sources` and frozen `qua.reports.citations` so two revisions served from the same URL remain distinguishable. The hosted engine binds a run-scoped wiki service when it assembles a run, keeping SQLAlchemy and DBOS dependencies outside the agent loop. [Hosted storage](../../trading_r1/saas/models.py), [citation handling](../../trading_r1/tools/web/cache.py), [hosted research engine](../../trading_r1/saas/engine.py), [tool assembly](../../trading_r1/assembly.py)

## What the wiki remembers

| Record | Identity and meaning |
| --- | --- |
| Entity and universe membership | Keep stable IDs for companies, listed instruments, sectors and macro topics. Map ticker aliases to instruments. Date index membership and entity relationships so historical scans use the intended universe. |
| Source revision | Identify a publisher item or provider series and retain its source ID, URL or provider reference, revision, publication time when available, and when Qua first observed that version. Keep original material to the extent permitted for that source. |
| Observation | A metric, value, unit, currency, period or instant, and basis such as consolidated quarterly results. Link it to a source revision. A restatement supersedes a prior observation. Derived values reference their input versions and calculation. |
| Event | A dated development with links to affected entities and one or more source revisions. Retain attribution and source disagreements. Prefer a verified filing identifier to group coverage. Keep uncertain matches separate. |
| Source coverage | Track successful checks by source, permitted scope, subject or universe, data family and time range. Store failures and partial results separately. A check can advance coverage even when the source publishes nothing new. |
| Brief revision | Concise company, sector or macro sections with evidence references for material claims. Distinguish reported facts from interpretation. Record the input versions and generation time so only affected sections need rebuilding. |

Record **what period the value describes**, **when the source published it**, and **when Qua learned it**. Freshness also uses the last successful coverage check. To answer “What did Qua know on that day?”, exclude revisions first seen later. A correction received today can therefore appear in today's changes while the underlying observation still belongs to last quarter.

## Reading, refreshing and writing

1. **Read the required evidence.** For "What changed at THYAO since my last review?", resolve the company, the analyst's prior `commit_seq` checkpoint (or saved scan cutoff), and the relevant disclosure feed. Freshness is cadence-aware and event-driven: KAP disclosures refresh after 15 minutes during BIST hours (`Europe/Istanbul`, Mon-Fri 10:00-18:00) and 1 hour off-hours; daily prices and valuation ratios refresh once per trading day after BIST close (or 15 minutes intraday on explicit request); quarterly statements refresh every 7 days or immediately when a new KAP `FR` filing or correction arrives; XU100 membership refreshes every 24 hours.
2. **Reuse or refresh by blast radius.** If coverage is sufficient, answer directly. For a single-company read with stale or missing sources, fetch just the gap synchronously behind a single-flight lock and bounded timeout while leaving stale LLM brief sections to regenerate asynchronously (returning fresh facts plus the prior brief marked `pending_refresh`). For a multi-company scan with more than 5 stale tickers, return immediately with explicit coverage counts and enqueue a background `qua_wiki_refresh` batch. On provider failure, surface the explicit error and any last-known dated value without silent fallback.
3. **Commit with monotonic `commit_seq`.** External HTTP calls run outside database transactions. When persisting changes, acquire a short end-of-transaction lock on `wiki.commit_counter` to allocate `commit_seq`, commit idempotent `source_revisions`, observations/supersessions, events, coverage advances, and pending brief markers together. An empty successful check advances `last_checked_at` and `covered_through` without burning a `commit_seq`.
4. **Publish and cite selectively.** A daily price or ratio observation updates `key_metrics` deterministically with zero LLM calls. A KAP `FR` disclosure or statement revision flags `latest_earnings` and `risks_and_uncertainties` for asynchronous LLM regeneration; `ODA`/`CA` disclosures or grouped events flag `recent_developments`. If newer inputs arrive mid-draft, discard the stale draft and regenerate from the newer `basis_hash`.

Use filing IDs, series keys and source-specific revision IDs where available. If a publisher silently revises an article at the same URL, detect the content change and preserve both versions. Stage 3 news ingestion uses two-tier linking: deterministic matching (KAP disclosure IDs, ticker symbols, canonical URLs, content hashes) runs first, followed by optional LLM clustering within a time window while keeping uncertain matches separate and never overwriting filing-backed metrics with news claims.

## Market scans and coverage

Start with a roster for the whole selected universe. Populate a thin, comparable set of metrics across that roster and deepen individual company briefs on demand. On-demand usage alone would bias a scan toward the companies analysts ask about most.

Save the scan definition, dated membership and committed wiki revision used by each scan. For example, define the change in operating margin as a percentage-point difference against the same quarter a year earlier, on the same reporting basis. A follow-up can identify revisions committed since that cutoff, including corrections to older periods.

For the proposed BIST 100 pilot, compare operating margins using the same period, statement basis and calculation. Identify issuers for which the metric is inapplicable. Save the membership version, selection criteria and wiki revision cutoff with each scan. Use committed changes since that cutoff for the next scan, including late-arriving filings and revisions. Report both the observation period and the date the change became known.

An illustrative result could say “100 members, 76 comparable, 14 awaiting filings, 6 stale after a feed error, 4 with an inapplicable metric. Of the 76 comparable issuers, 8 improved by at least two percentage points.” The membership is accounted for, and an analyst can open the inputs behind each match. Structured observations determine the ranking. The LLM can explain a match from the cited facts.

## Access and ownership

Use a **Hybrid tenancy model**:

- **Shared `wiki` schema (global market layer):** Canonical entities, universe memberships, approved source revisions, structured financial observations, grouped events, source coverage, and neutral company/sector/macro briefs. Read-only to `qua_api`; writable only by deterministic source adapters and the platform brief writer.
- **Workspace-scoped `qua` schema (tenant overlay under RLS):** Saved scan definitions and run history (workspace-shared), per-analyst review checkpoints (`qua.wiki_review_checkpoints`), uploaded PDFs, and workspace-private notes/overlays (`qua.wiki_workspace_notes`). Findings from agent `web.search`, `web.visit`, or uploaded PDFs never mutate the shared `wiki` layer.
- **Cost and retention boundaries:** Shared brief regeneration and Stage 3 LLM clustering draw from a dedicated platform/operator token budget using a configurable wiki model profile, never workspace quota; workspace-private briefs charge the workspace's quota. Official permitted filings (KAP) retain full structured content (`full_structured`), while third-party news outlets retain metadata, short excerpt/summary, and content hash only (`metadata_excerpt`).

## Delivery and acceptance

| Stage | Deliverable | Evidence it works |
| --- | --- | --- |
| 1. One company, on demand | Connect IstFin KAP + ratios and `borsapy` statements/prices to `wiki` tables, read/write-through tools, and read-only API endpoints. | A second session reuses fresh evidence with zero upstream or summary calls for the wiki lookup. An unchanged recheck updates only coverage. A restatement updates the brief while the original report still cites its original `wiki_source_revision_id` and `revision_tag`. |
| 2. One market scan | Add dated XU100 membership, curated core metrics (`XI_29`/`UFRS` + `inapplicable` flags for financials), saved scan cutoffs, and `qua_wiki_refresh` batching. | Every universe member is accounted for. Missing, `inapplicable`, and stale data have explicit reasons. Scans with >5 stale issuers return immediately and refresh in background. A late filing appears in the next scan via `commit_seq`. |
| 3. Asynchronous feeds | Connect a Stage 3 news crawler and periodic data fetcher to `qua_wiki_crawl`, persisting cursors after durable batch commits and applying two-tier event grouping. | A worker can restart and replay a batch without duplicating changes or skipping coverage. A real data revision triggers one current brief update. Source lag, failed checks, and pending briefs are visible per feed without starving `qua_research`. |

## Locked pilot decisions

All Stage 1-3 product and architecture choices are locked in [the technical specification](stock-wiki-spec.md):
- **Target runtime:** Hosted Qua SaaS (PostgreSQL + DBOS); Stage 1 is agent-tool-first with read-only API endpoints before `web/` UI pages.
- **Pilot universe & metrics:** Market-agnostic entity schema seeded with BIST 100 (`XU100`), tracking a curated core metric set (`revenue`, `operating_profit`, `net_income`, `operating_margin`, `ebitda`, `net_debt`, `pe`, `pb`, `ev_sales`, `ev_ebitda`, `peg`, `close_price_adj`).
- **Sources:** IstFin (KAP disclosures + daily ratios) and `borsapy` (XU100 roster, quarterly Is Yatirim statements, split-adjusted TRY daily prices), tagged with explicit `reuse_policy`.
- **Change & refresh rules:** Monotonic `commit_seq` watermarks, single-company sync data refresh + async brief writer, immediate partial scan return above 5 stale tickers, and separate DBOS priority queues (`qua_wiki_refresh`, `qua_wiki_briefs`, `qua_wiki_crawl`).
