# Qua stock research wiki: technical specification

This specification turns the [high-level design](stock-wiki-design.md) into an implementation-ready blueprint for hosted Qua SaaS (PostgreSQL + DBOS). It covers the `wiki` and `qua` database schemas, monotonic `commit_seq` ingestion, freshness and blast-radius rules, agent tools, selective brief generation, DBOS queues, and Stage 1-3 delivery.

## 1. Architecture and package boundaries

Qua enforces a strict downward import hierarchy (`AGENTS.md` and `CONTRIBUTING.md`):

- `trading_r1/contract/` imports neither `runtime` nor `tools`.
- `trading_r1/runtime/` must not import `tools/` or `saas/`.
- `trading_r1/tools/` stays decoupled from SQLAlchemy and DBOS internals.

To preserve those boundaries while giving research tools access to PostgreSQL-backed wiki reads and write-through ingestion in hosted runs, define a narrow protocol in `trading_r1/tools/data/wiki_port.py` (or a small `ContextVar` scope similar to `reuse_scope()` in [reuse.py](../../trading_r1/tools/data/reuse.py#L85)) and implement it inside `trading_r1/saas/wiki/`:

```text
trading_r1/
  tools/
    data/
      wiki_port.py          # Protocol + ContextVar scope (no SQLAlchemy/DBOS imports)
      market/
        wiki.py             # Agent ToolSpecs: data.market.wiki_*
        istfin.py           # Optional post-fetch write-through hook via wiki_port
        bist_data.py        # Optional post-fetch write-through hook via wiki_port
  saas/
    wiki/
      __init__.py
      models.py             # SQLAlchemy Core tables for `wiki` schema + `qua` wiki overlays
      commits.py            # `commit_counter` lock + `wiki.commits` allocation
      freshness.py          # BIST market-hours / event-driven staleness policy
      adapters.py           # Deterministic normalizers for IstFin & borsapy payloads
      ingestion.py          # Idempotent revision/observation/event/coverage commits
      query.py              # Brief reads, commit_seq diff queries, scan execution
      briefs.py             # Typed section planner, basis_hash, optimistic publisher
      jobs.py               # DBOS steps/workflows for refresh, briefs, and Stage 3 crawl
      service.py            # Concrete WikiService bound per run in HostedResearchEngine
    migrations/versions/
      0003_stock_wiki.py    # Alembic migration for `wiki` schema, `qua` overlays, grants
```

### Engine binding

In [HostedResearchEngine.execute](../../trading_r1/saas/engine.py#L368), bind a `WikiService` instance (scoped to `req.workspace_id`, `req.requested_by`, and run metadata) inside the `with` context alongside `reuse_scope()` and `pin_public_fetches()`:

- When no wiki scope is active (local CLI/TUI runs or offline tool unit tests without a mock wiki port), existing `data.market.*` tools run unchanged with zero database calls, and `data.market.wiki_*` tools raise an explicit `ToolError` explaining that the stock wiki requires a hosted workspace context.
- When a wiki scope is active, `data.market.wiki_*` tools read/write through `WikiService`, and `istfin_*` / `bist` tools forward validated payloads to `WikiService.ingest_tool_output(...)` respecting each source's `reuse_policy`.

## 2. PostgreSQL schema (`wiki` and `qua`)

### Role and RLS model

Keep the three existing PostgreSQL roles defined in [the SaaS data model](data-model.md#L163):

| Role | `wiki` schema privileges | `qua` schema privileges |
| --- | --- | --- |
| `qua_migrator` | Owns DDL (`CREATE`, `ALTER`, migrations) | Owns DDL and RLS policies |
| `qua_api` | `USAGE` on schema + `SELECT` on all `wiki.*` tables | Existing RLS-enforced DML on `qua.*` (including `qua.wiki_*`) |
| `qua_worker` | `USAGE` on schema + `SELECT, INSERT, UPDATE, DELETE` on `wiki.*` | Existing RLS-enforced DML on `qua.*` |

`wiki.*` tables have **no `workspace_id` column** and **no tenant RLS**: they hold global public market facts, approved disclosures, grouped market events, and neutral briefs. Only deterministic adapters and the platform brief writer mutate `wiki.*`. Tenant overlays live in `qua.wiki_*` tables with `workspace_id` composite keys and the same `SET LOCAL app.workspace_id` RLS policies as `qua.sessions` and `qua.runs`.

### `wiki` schema tables

#### `wiki.commit_counter` and `wiki.commits`

```sql
CREATE TABLE wiki.commit_counter (
    id SMALLINT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    next_seq BIGINT NOT NULL DEFAULT 1
);

INSERT INTO wiki.commit_counter (id, next_seq) VALUES (1, 1) ON CONFLICT DO NOTHING;

CREATE TABLE wiki.commits (
    commit_seq BIGINT PRIMARY KEY,
    actor_kind TEXT NOT NULL CHECK (actor_kind IN ('on_demand', 'write_through', 'brief_writer', 'crawler', 'fetcher', 'backfill')),
    provider TEXT NULL,
    summary TEXT NOT NULL,
    committed_at TIMESTAMPTZ NOT NULL
);
```

#### `wiki.entities`, `wiki.entity_aliases`, `wiki.universe_memberships`

Market-agnostic entity model (`exchange`, `ticker`, `isin`, `currency`), seeded with BIST 100 (`XIST:XU100`) for the pilot:

```sql
CREATE TABLE wiki.entities (
    id UUID PRIMARY KEY,
    entity_kind TEXT NOT NULL CHECK (entity_kind IN ('company', 'instrument', 'sector', 'macro_topic', 'index')),
    canonical_key TEXT NOT NULL UNIQUE, -- e.g. 'XIST:THYAO', 'XIST:XU100', 'SECTOR:XBANK', 'MACRO:TR_CPI'
    exchange TEXT NULL,                 -- e.g. 'XIST'
    ticker TEXT NULL,                   -- e.g. 'THYAO'
    isin TEXT NULL,
    name TEXT NOT NULL,
    currency TEXT NULL,                 -- e.g. 'TRY'
    sector TEXT NULL,
    financial_group TEXT NULL CHECK (financial_group IS NULL OR financial_group IN ('XI_29', 'UFRS')),
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL
);

CREATE TABLE wiki.entity_aliases (
    alias_kind TEXT NOT NULL CHECK (alias_kind IN ('ticker', 'isin', 'provider_code', 'name_norm')),
    alias_value TEXT NOT NULL,
    entity_id UUID NOT NULL REFERENCES wiki.entities(id) ON DELETE CASCADE,
    PRIMARY KEY (alias_kind, alias_value)
);

CREATE TABLE wiki.universe_memberships (
    id UUID PRIMARY KEY,
    universe_entity_id UUID NOT NULL REFERENCES wiki.entities(id) ON DELETE CASCADE,
    member_entity_id UUID NOT NULL REFERENCES wiki.entities(id) ON DELETE CASCADE,
    effective_from DATE NOT NULL,
    effective_to DATE NULL,
    source_revision_id UUID NOT NULL,   -- FK to wiki.source_revisions(id)
    commit_seq BIGINT NOT NULL REFERENCES wiki.commits(commit_seq),
    CHECK (effective_to IS NULL OR effective_to >= effective_from)
);
CREATE INDEX ix_wiki_universe_active
    ON wiki.universe_memberships (universe_entity_id, effective_from, effective_to);
```

#### `wiki.source_revisions`

Immutable log of every observed source payload or updated article version. Enforces `reuse_policy` and copyright-safe `retention_mode`:

```sql
CREATE TABLE wiki.source_revisions (
    id UUID PRIMARY KEY,
    provider TEXT NOT NULL,             -- 'istfin', 'borsapy', 'kap_rss', 'news_feed'
    source_kind TEXT NOT NULL,          -- 'kap_disclosure', 'ratio_series', 'statement', 'price_series', 'index_roster', 'news_article'
    external_id TEXT NOT NULL,          -- e.g. KAP disclosure ID '900123', or canonical URL hash
    url TEXT NULL,
    revision_key TEXT NOT NULL,         -- provider revision / updated_at / content_sha256[:16]
    content_sha256 TEXT NOT NULL,
    reuse_policy TEXT NOT NULL CHECK (reuse_policy IN ('public_factual', 'licensed_shared', 'metadata_only')),
    retention_mode TEXT NOT NULL CHECK (retention_mode IN ('full_structured', 'metadata_excerpt')),
    title TEXT NOT NULL,
    published_at TIMESTAMPTZ NULL,
    observed_at TIMESTAMPTZ NOT NULL,
    raw_payload JSONB NULL,             -- populated only when retention_mode = 'full_structured'
    excerpt TEXT NULL,                  -- short excerpt/summary when retention_mode = 'metadata_excerpt'
    is_update BOOLEAN NOT NULL DEFAULT FALSE,
    is_correction BOOLEAN NOT NULL DEFAULT FALSE,
    supersedes_revision_id UUID NULL REFERENCES wiki.source_revisions(id),
    commit_seq BIGINT NOT NULL REFERENCES wiki.commits(commit_seq),
    UNIQUE (provider, source_kind, external_id, revision_key)
);
CREATE INDEX ix_wiki_source_revisions_commit ON wiki.source_revisions (commit_seq);
CREATE INDEX ix_wiki_source_revisions_url ON wiki.source_revisions (url) WHERE url IS NOT NULL;
```

#### `wiki.observations`

Bi-temporal versioned structured observations (`published_at`, `observed_at`, `period_start`, `period_end`, `superseded_by`) for the curated core metric set (`revenue`, `operating_profit`, `net_income`, `operating_margin`, `ebitda`, `net_debt`, `pe`, `pb`, `ev_sales`, `ev_ebitda`, `peg`, `close_price_adj`):

```sql
CREATE TABLE wiki.observations (
    id UUID PRIMARY KEY,
    entity_id UUID NOT NULL REFERENCES wiki.entities(id) ON DELETE CASCADE,
    metric_key TEXT NOT NULL,
    period_type TEXT NOT NULL CHECK (period_type IN ('instant', 'quarter', 'annual', 'ttm')),
    period_start DATE NULL,
    period_end DATE NOT NULL,
    reporting_basis TEXT NOT NULL,      -- 'XI_29', 'UFRS', 'market_bar_split_adj', 'istfin_ratio'
    status TEXT NOT NULL CHECK (status IN ('available', 'inapplicable', 'missing')),
    inapplicable_reason TEXT NULL,      -- e.g. 'UFRS financial institution: industrial operating margin inapplicable'
    value_numeric NUMERIC NULL,
    unit TEXT NOT NULL,                 -- 'TRY', 'ratio', 'multiple', 'pct_points'
    currency TEXT NULL,                 -- 'TRY', 'USD', NULL for dimensionless ratios
    source_revision_id UUID NOT NULL REFERENCES wiki.source_revisions(id),
    derived_from JSONB NULL,            -- list of input observation IDs/revisions for derived metrics
    published_at TIMESTAMPTZ NULL,
    observed_at TIMESTAMPTZ NOT NULL,
    superseded_by UUID NULL REFERENCES wiki.observations(id),
    commit_seq BIGINT NOT NULL REFERENCES wiki.commits(commit_seq),
    CHECK (
        (status = 'available' AND value_numeric IS NOT NULL)
        OR (status IN ('inapplicable', 'missing') AND value_numeric IS NULL)
    )
);

CREATE UNIQUE INDEX uq_wiki_observations_active
    ON wiki.observations (entity_id, metric_key, period_type, period_end, reporting_basis)
    WHERE superseded_by IS NULL;

CREATE INDEX ix_wiki_observations_commit ON wiki.observations (commit_seq);
CREATE INDEX ix_wiki_observations_scan
    ON wiki.observations (metric_key, period_type, period_end, reporting_basis)
    WHERE superseded_by IS NULL;
```

#### `wiki.events`, `wiki.event_entities`, `wiki.event_sources`

Groups multiple source revisions covering the same filing or news development under one event while retaining attribution:

```sql
CREATE TABLE wiki.events (
    id UUID PRIMARY KEY,
    event_kind TEXT NOT NULL CHECK (event_kind IN ('filing', 'earnings', 'corporate_action', 'news', 'macro_release', 'price_move')),
    primary_filing_key TEXT NULL UNIQUE, -- e.g. 'kap:900123' when verified by KAP disclosure ID
    title TEXT NOT NULL,
    summary TEXT NOT NULL,
    event_at TIMESTAMPTZ NOT NULL,
    observed_at TIMESTAMPTZ NOT NULL,
    confidence NUMERIC(3, 2) NOT NULL DEFAULT 1.00,
    grouping_tier TEXT NOT NULL DEFAULT 'deterministic' CHECK (grouping_tier IN ('deterministic', 'llm_clustered')),
    commit_seq BIGINT NOT NULL REFERENCES wiki.commits(commit_seq)
);

CREATE TABLE wiki.event_entities (
    event_id UUID NOT NULL REFERENCES wiki.events(id) ON DELETE CASCADE,
    entity_id UUID NOT NULL REFERENCES wiki.entities(id) ON DELETE CASCADE,
    role TEXT NOT NULL DEFAULT 'subject', -- 'subject', 'sector', 'macro', 'mentioned'
    confidence NUMERIC(3, 2) NOT NULL DEFAULT 1.00,
    PRIMARY KEY (event_id, entity_id, role)
);

CREATE TABLE wiki.event_sources (
    event_id UUID NOT NULL REFERENCES wiki.events(id) ON DELETE CASCADE,
    source_revision_id UUID NOT NULL REFERENCES wiki.source_revisions(id) ON DELETE CASCADE,
    is_primary BOOLEAN NOT NULL DEFAULT FALSE,
    attribution TEXT NULL,
    PRIMARY KEY (event_id, source_revision_id)
);
```

#### `wiki.source_coverage`

Separates **when a source was checked** (`last_checked_at`, `covered_through`) from **when its content changed** (`last_changed_at`, `last_commit_seq`):

```sql
CREATE TABLE wiki.source_coverage (
    provider TEXT NOT NULL,
    data_family TEXT NOT NULL,          -- 'kap_disclosures', 'daily_ratios', 'daily_prices', 'financial_statements', 'index_roster', 'news_feed'
    subject_key TEXT NOT NULL,          -- e.g. 'XIST:THYAO', 'XIST:XU100', 'global:kap'
    scope_params JSONB NOT NULL DEFAULT '{}'::jsonb,
    covered_from TIMESTAMPTZ NULL,
    covered_through TIMESTAMPTZ NULL,
    last_checked_at TIMESTAMPTZ NOT NULL,
    last_changed_at TIMESTAMPTZ NULL,
    last_commit_seq BIGINT NULL REFERENCES wiki.commits(commit_seq),
    status TEXT NOT NULL CHECK (status IN ('ok', 'partial', 'error')),
    error_code TEXT NULL,
    error_message TEXT NULL,
    cursor_state JSONB NULL,            -- provider pagination / Stage 3 feed cursor
    invalidated_at TIMESTAMPTZ NULL,    -- set immediately when KAP FR arrives for statements
    PRIMARY KEY (provider, data_family, subject_key)
);
```

#### `wiki.brief_sections`, `wiki.brief_section_state`, `wiki.platform_llm_usage`

```sql
CREATE TABLE wiki.brief_sections (
    id UUID PRIMARY KEY,
    entity_id UUID NOT NULL REFERENCES wiki.entities(id) ON DELETE CASCADE,
    section_key TEXT NOT NULL CHECK (section_key IN (
        'key_metrics', 'overview', 'latest_earnings', 'recent_developments', 'risks_and_uncertainties'
    )),
    version INT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('current', 'superseded', 'failed')),
    body_markdown TEXT NOT NULL,
    structured_data JSONB NOT NULL DEFAULT '{}'::jsonb,
    citations JSONB NOT NULL DEFAULT '[]'::jsonb, -- [{source_revision_id, url, title, revision_tag, published_at}]
    input_versions JSONB NOT NULL DEFAULT '{}'::jsonb,
    basis_hash TEXT NOT NULL,
    model TEXT NOT NULL,                -- 'deterministic' for key_metrics, else profile model name
    generated_at TIMESTAMPTZ NOT NULL,
    commit_seq BIGINT NOT NULL REFERENCES wiki.commits(commit_seq),
    UNIQUE (entity_id, section_key, version)
);

CREATE TABLE wiki.brief_section_state (
    entity_id UUID NOT NULL REFERENCES wiki.entities(id) ON DELETE CASCADE,
    section_key TEXT NOT NULL,
    current_section_id UUID NULL REFERENCES wiki.brief_sections(id),
    pending_basis_hash TEXT NULL,
    pending_since TIMESTAMPTZ NULL,
    last_error TEXT NULL,
    PRIMARY KEY (entity_id, section_key)
);

CREATE TABLE wiki.platform_llm_usage (
    usage_date DATE PRIMARY KEY,
    budget_tokens BIGINT NOT NULL,
    reserved_tokens BIGINT NOT NULL DEFAULT 0,
    used_tokens BIGINT NOT NULL DEFAULT 0,
    updated_at TIMESTAMPTZ NOT NULL
);
```

### `qua` schema additions (tenant overlays and citation pinning)

1. **Extend `qua.session_sources` (`trading_r1/saas/models.py`):**
   - Add `wiki_source_revision_id UUID NULL REFERENCES wiki.source_revisions(id)` and `revision_tag TEXT NULL`.
   - Replace `uq_session_sources_url` (`UNIQUE (workspace_id, session_id, url)`) with a unique functional index:
     `CREATE UNIQUE INDEX uq_session_sources_url_rev ON qua.session_sources (workspace_id, session_id, url, COALESCE(revision_tag, ''))`.
   - Extend `Citation` and `FetchCache` in [cache.py](../../trading_r1/tools/web/cache.py#L24) with `revision_tag: str | None = None` and key `_cited_index` by `(url, revision_tag or "")`, and carry `wiki_source_revision_id` and `revision_tag` into frozen `qua.reports.citations` JSONB. Two revisions served from the same URL stay distinct in saved reports.

2. **Add tenant wiki overlay tables in `qua` (all composite-keyed by `workspace_id`, protected by existing RLS):**

```sql
CREATE TABLE qua.wiki_saved_scans (
    workspace_id UUID NOT NULL REFERENCES qua.workspaces(id) ON DELETE CASCADE,
    id UUID NOT NULL,
    name TEXT NOT NULL,
    universe_key TEXT NOT NULL,         -- e.g. 'XIST:XU100'
    definition JSONB NOT NULL,          -- metric, period, comparison basis, filters
    created_by UUID NOT NULL,
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (workspace_id, id),
    FOREIGN KEY (workspace_id, created_by) REFERENCES qua.memberships(workspace_id, user_id)
);

CREATE TABLE qua.wiki_scan_runs (
    workspace_id UUID NOT NULL REFERENCES qua.workspaces(id) ON DELETE CASCADE,
    id UUID NOT NULL,
    scan_id UUID NOT NULL,
    membership_as_of DATE NOT NULL,
    wiki_commit_seq BIGINT NOT NULL REFERENCES wiki.commits(commit_seq),
    coverage_summary JSONB NOT NULL,    -- {total, comparable, awaiting_filings, stale, provider_error, inapplicable}
    results JSONB NOT NULL,
    created_by UUID NOT NULL,
    created_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (workspace_id, id),
    FOREIGN KEY (workspace_id, scan_id) REFERENCES qua.wiki_saved_scans(workspace_id, id) ON DELETE CASCADE,
    FOREIGN KEY (workspace_id, created_by) REFERENCES qua.memberships(workspace_id, user_id)
);

CREATE TABLE qua.wiki_review_checkpoints (
    workspace_id UUID NOT NULL,
    user_id UUID NOT NULL,
    scope_kind TEXT NOT NULL CHECK (scope_kind IN ('entity', 'universe', 'scan', 'global')),
    scope_key TEXT NOT NULL,
    last_commit_seq BIGINT NOT NULL REFERENCES wiki.commits(commit_seq),
    reviewed_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (workspace_id, user_id, scope_kind, scope_key),
    FOREIGN KEY (workspace_id, user_id) REFERENCES qua.memberships(workspace_id, user_id) ON DELETE CASCADE
);

CREATE TABLE qua.wiki_workspace_notes (
    workspace_id UUID NOT NULL REFERENCES qua.workspaces(id) ON DELETE CASCADE,
    id UUID NOT NULL,
    entity_id UUID NOT NULL REFERENCES wiki.entities(id) ON DELETE CASCADE,
    section_key TEXT NULL,
    body_markdown TEXT NOT NULL,
    source_refs JSONB NOT NULL DEFAULT '[]'::jsonb, -- workspace web.visit URLs or session attachment IDs
    created_by UUID NOT NULL,
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (workspace_id, id),
    FOREIGN KEY (workspace_id, created_by) REFERENCES qua.memberships(workspace_id, user_id)
);
```

## 3. Commit-ordered ledger and ingestion protocol

All contributors (on-demand research, tool write-through, Stage 3 news crawler, periodic data fetcher) call the same `IngestionService` methods. Every run follows this sequence:

1. **Fetch outside DB transactions:** Execute IstFin / `borsapy` / feed HTTP calls outside PostgreSQL transactions. Validate schema, currency, units, and `reuse_policy`. Compute `content_sha256`.
2. **Idempotency check & short write transaction:** Open a DB transaction:
   - Check if `(provider, source_kind, external_id, revision_key)` already exists in `wiki.source_revisions`.
   - If the check succeeded with **no new or changed items**, update `wiki.source_coverage` (`last_checked_at`, `covered_through`, `status='ok'`, `error_code=NULL`, `cursor_state`), clear `invalidated_at` if applicable, and commit **without** locking `wiki.commit_counter` or creating a `wiki.commits` row.
   - If mutations exist (new source revisions, observations, supersessions, events, or membership updates), lock `wiki.commit_counter` (`SELECT next_seq FROM wiki.commit_counter WHERE id = 1 FOR UPDATE`), allocate `commit_seq = next_seq`, increment `next_seq`, insert into `wiki.commits`, and write all mutations stamped with that `commit_seq`.
   - Because `commit_seq` is allocated at commit time inside a ~1-5ms lock, any query for `commit_seq > :cutoff_seq` is strictly monotonic and never misses an overlapping ingestion batch whose external HTTP fetch started earlier.
3. **Supersession and restatement handling:**
   - When a revised observation arrives for an active `(entity_id, metric_key, period_type, period_end, reporting_basis)`, compare `value_numeric`, `status`, and `source_revision_id`. If materially changed, insert the new `wiki.observations` row with `superseded_by = NULL` and update the prior row's `superseded_by = new_id`.
   - When a new KAP `FR` (financial report) disclosure or correction arrives for an issuer, immediately set `invalidated_at = now()` on that issuer's `('borsapy', 'financial_statements', canonical_key)` row in `wiki.source_coverage` so the next read refreshes quarterly statements even within the 7-day default window.
4. **Partial pagination failures:** If a paginated feed succeeds through page 2 and fails on page 3, commit pages 1-2 with the last valid cursor in `cursor_state` and set `status = 'partial'` with `error_code` / `error_message` on `wiki.source_coverage`. Never advance `covered_through` past the verified gap.

## 4. Freshness rules, single-flight refresh, and blast-radius policy

### Default freshness policy (`Europe/Istanbul`)

| Data family | Provider | Freshness rule | Event invalidation |
| --- | --- | --- | --- |
| `kap_disclosures` | IstFin (`/v1/news`) | 15m during BIST hours (Mon-Fri 10:00-18:00 TRT); 60m off-hours | Immediate on explicit `force_refresh` |
| `daily_prices` | `borsapy` (TRY split-adj) | Once per trading day after 18:15 TRT close (15m intraday if requested) | Re-check on corporate action (`CA`) disclosure |
| `daily_ratios` | IstFin (`/v1/ratios`) | Once per trading day after 18:15 TRT close | Re-check when new `FR` or daily close arrives |
| `financial_statements` | `borsapy` (Is Yatirim) | 7 days | Immediate (`invalidated_at`) on any new KAP `FR` disclosure or correction |
| `index_roster` | `borsapy` (`XU100`) | 24 hours | Manual/admin rebalance trigger |

KAP freshness is the age of the last successful source check, not the age of the latest disclosure. During weekday 10:00-18:00 Istanbul time, coverage expires after 15 minutes; otherwise it expires after one hour. This gates an on-demand or scheduled fetch and does not create a separate 15-minute KAP polling job. IstFin must be enabled for these reads.

### Single-flight coalescing and blast-radius split

- **Single-company reads:** Acquire a per-key PostgreSQL advisory lock (`pg_try_advisory_xact_lock` or lease row on `(provider, data_family, subject_key)`) inside a short coordinator step, or join an in-flight refresh with a bounded wait (default 8s for IstFin/`borsapy` source fetch). Source facts return synchronously; stale LLM brief sections return the current published section tagged `pending_refresh = true` and enqueue `qua_wiki_briefs`.
- **Multi-company scans:** Evaluate `wiki.source_coverage` across all universe members.
  - If `stale_count <= 5`, refresh the missing issuers synchronously (bounded total budget 12s).
  - If `stale_count > 5`, return immediately with the available comparable set, explicit accounting (`total_members`, `comparable`, `awaiting_filings`, `stale_refresh_queued`, `provider_error`, `inapplicable`), and enqueue `qua_wiki_refresh` in DBOS.
- **No silent fallback:** If IstFin or `borsapy` fails, record `status = 'error'` on `wiki.source_coverage`, surface the typed `ToolError` or error summary, and show the last-known dated observation rather than silently substituting another provider.

## 5. Agent tools, write-through hooks, and HTTP endpoints

All agent tools register under the existing `market` domain in [taxonomy.py](../../trading_r1/runtime/taxonomy.py#L81) (`data.market.*`, `tier="deferred"`, `result_kind="data"`):

| Tool `display_name` | Wire `name` | Purpose and side effects |
| --- | --- | --- |
| `data.market.wiki_brief` | `data_market_wiki_brief` | Read company brief sections, `key_metrics`, freshness timestamps, `pending_refresh` flags, and workspace overlay notes. Triggers bounded single-company source sync + async brief job if stale. |
| `data.market.wiki_changes` | `data_market_wiki_changes` | Query `wiki.events` and `wiki.observations` where `commit_seq > cutoff` (from `since_commit_seq`, a saved `scan_id`, or the caller's `qua.wiki_review_checkpoints`). Optionally advances the checkpoint. |
| `data.market.wiki_scan` | `data_market_wiki_scan` | Run or replay a structured universe scan (e.g. BIST 100 operating margin YoY on `XI_29`/`UFRS`), persisting `qua.wiki_scan_runs` with `membership_as_of` and `wiki_commit_seq` when `save_as` is provided. |
| `data.market.wiki_note` | `data_market_wiki_note` | Read/write `qua.wiki_workspace_notes` for analyst notes and `web.visit`/PDF findings. Never writes to the `wiki` schema. |

### Transparent write-through

When `data.market.istfin_news`, `data.market.istfin_disclosure`, `data.market.istfin_ratios` ([istfin.py](../../trading_r1/tools/data/market/istfin.py)), or `data.market.bist` ([bist_data.py](../../trading_r1/tools/data/market/bist_data.py)) succeed inside a hosted run with an active `wiki_port`, they call `wiki_port.record_tool_fetch(...)` in the background/post-step so approved provider data fetched during ad-hoc research populates `wiki` without requiring the agent to call a second ingestion tool.

### Stage 1-2 read-only HTTP API (under workspace auth + RLS)

Add lightweight read endpoints in `trading_r1/saas/` so `web/` pages can consume the same data in Stage 2+:

- `GET /api/workspaces/{workspace_id}/wiki/entities/{canonical_key}/brief`
- `GET /api/workspaces/{workspace_id}/wiki/changes?since_commit_seq=...`
- `GET /api/workspaces/{workspace_id}/wiki/scans` and `GET /api/workspaces/{workspace_id}/wiki/scans/{scan_id}/runs/{run_id}`

## 6. Selective brief writer and optimistic concurrency

Each company entity has five fixed section keys:

1. `key_metrics` (deterministic, zero LLM calls): Rebuilt inline during ingestion commit whenever `daily_prices`, `daily_ratios`, or `financial_statements` observations change.
2. `overview` (LLM): Updated on profile/sector change or major corporate event.
3. `latest_earnings` (LLM): Flagged when a KAP `FR` disclosure or quarterly/annual statement observation changes.
4. `recent_developments` (LLM): Flagged when a KAP `ODA`/`CA`/`DG`/`DUY` disclosure or grouped news event arrives.
5. `risks_and_uncertainties` (LLM): Flagged on `FR` filings, restatements/corrections, or material risk events.

### Concurrency and cost control

- **Triggering:** Ingestion computes a deterministic `basis_hash` from the latest input IDs/versions for each affected section and sets `wiki.brief_section_state.pending_basis_hash = basis_hash` (and `pending_since = now()` if newly dirty), then enqueues a `qua_wiki_briefs` job keyed by `(entity_id, section_key, basis_hash)`.
- **Platform budget:** Before invoking the configured `wiki_model_profile`, the brief worker reserves and settles tokens against `wiki.platform_llm_usage` (separate from `qua.workspace_quota_periods`).
- **Optimistic publish:** After generating the cited markdown (referencing `wiki.source_revisions` IDs), the worker locks `wiki.brief_section_state` (`FOR UPDATE`). If `pending_basis_hash != draft_basis_hash`, newer facts arrived mid-generation: discard the stale draft and enqueue one fresh job for the current `pending_basis_hash`. Otherwise, mark the previous `wiki.brief_sections` row `superseded`, insert the new `current` row, clear `pending_basis_hash`, and commit.

## 7. DBOS priority queues and Stage 3 feeds

Extend [HostedConfig](../../trading_r1/saas/config.py#L90) and [worker.py](../../trading_r1/saas/worker.py) with dedicated wiki queues alongside `qua_research`:

| Queue name | Purpose | Concurrency / rate guard |
| --- | --- | --- |
| `qua_research` | Interactive user research runs | Existing `queue_concurrency` / `workspace_concurrency` |
| `qua_wiki_refresh` | Single-company stale fallback & scan gap batches | Bounded per-provider semaphore (`istfin`, `borsapy`) |
| `qua_wiki_briefs` | Asynchronous LLM brief section generation | Concurrency cap + `wiki.platform_llm_usage` check |
| `qua_wiki_crawl` | Stage 3 scheduled news crawler & periodic fetchers | Lowest priority; shares per-provider rate budget |

### Stage 3 news crawler & periodic fetchers

- **Periodic data fetcher:** Polls `XU100` KAP `FR` list, daily prices, and daily ratios after BIST close via `IngestionService` (60s refresh timeout per issuer, atomic `cursor_state`). When sector metadata is missing, reporting-group lookup probes `XI_29` and `UFRS` and accepts the group only if a single group returns statement rows (empty or ambiguous responses fail explicitly).
- **RSS news ingestion:** Fetch configured feeds with conditional HTTP GET and public-IP guards. Retain the headline, a 500-character excerpt, metadata, and content hash (`metadata_excerpt`). Foreks article bodies are read once per item over HTTP to extract that excerpt and match entities; the body itself is never stored. Article URLs are stored for citations.
- **News crawler two-tier linking:**
  1. **Tier 1 (deterministic):** Match explicit KAP disclosure IDs (`kap.org.tr/tr/Bildirim/<id>`), canonical URLs, content hashes, and company or ticker mentions in the headline, the stored excerpt and the Foreks body used to build it. Articles citing an existing KAP disclosure attach to that `wiki.events` row (`is_primary = false`) without overwriting filing figures.
  2. **Tier 2 (optional LLM clustering):** Runs on every crawl pass using a composite `(commit_seq, event_id)` cursor (`cluster_reviewed_seq`) and `wiki.event_redirects` (`0004_wiki_event_redirects`) with one bounded output-token retry on truncation. Low-confidence matches (`confidence < 0.80`) stay separate, and news claims never overwrite filing-backed `wiki.observations`.
- **Broker reports (opt-in):** `wiki_foreks_reports_enabled` adds the Foreks analysis index (`llms-analysis.txt`). Each new bulletin is read from `news-content.foreks.com`, its public HTTPS PDF attachment is parsed for the first ten pages, and only metadata, a 500-character excerpt and entity links are stored (`broker_report`, `metadata_only`, `metadata_excerpt`). Items without prose or with scanned PDFs are skipped, and failed reads are queued in `pending_reports` for bounded retries on subsequent passes.

## 8. Stage 1-3 deliverables and offline test plan

| Stage | Deliverables | Offline `unittest` verification (mocked HTTP/providers + PostgreSQL) |
| --- | --- | --- |
| **Stage 1** | Migration `0003_stock_wiki.py`, `wiki_port.py`, IstFin/`borsapy` adapters, `IngestionService`, `data.market.wiki_brief`, `data.market.wiki_changes`, `data.market.wiki_note`, `qua_wiki_briefs` job, `session_sources`/`Citation` `revision_tag` support. | Verify `qua_api` cannot write to `wiki.*`; verify second session reuses fresh THYAO coverage with zero upstream calls; verify unchanged check advances `last_checked_at` without incrementing `commit_seq`; verify restatement supersedes observation, triggers `latest_earnings` refresh, and preserves original `revision_tag` in prior frozen reports. |
| **Stage 2** | `wiki.universe_memberships` for `XU100`, curated core financial metrics (`XI_29`/`UFRS` + `inapplicable` bank/insurer rules), `data.market.wiki_scan`, `qua.wiki_saved_scans`, `qua.wiki_scan_runs`, `qua.wiki_review_checkpoints`, `qua_wiki_refresh` batching. | Verify BIST 100 scan accounts for all 100 members (`comparable`, `awaiting_filings`, `stale_refresh_queued`, `provider_error`, `inapplicable`); verify `<= 5` vs. `> 5` stale-ticker blast-radius split; verify `commit_seq > cutoff` catches late filings and concurrent commits without gaps. |
| **Stage 3** | `qua_wiki_crawl` DBOS schedules, Stage 3 news adapter (`metadata_excerpt`), periodic post-close BIST fetcher, two-tier event clustering, feed lag & error status queries. | Verify crash/replay idempotency with persisted `cursor_state`; verify 5 news articles citing 1 KAP filing group under 1 `wiki.events` row while uncertain matches stay separate; verify third-party news stores `metadata_excerpt` with `raw_payload = NULL` and never overwrites `wiki.observations`. |
