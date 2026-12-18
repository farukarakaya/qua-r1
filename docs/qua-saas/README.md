# Qua multi-tenant SaaS plan

Launch an invite-only web workspace for small BIST research teams. An analyst asks a company research question, follows the run live, and returns to a saved report with citations. Each team has its own workspace. FastAPI handles identity and workspace access, PostgreSQL stores the research record, and DBOS runs research in a separate Python worker.

- [Data model and entity relationship diagram](data-model.md)
- [Hosted BIST research and Catalyst Radar](../../MANUAL.md#hosted-bist-research)
- [Custom analyst, reader and wiki model profiles](../custom-model-endpoints.md#separate-hosted-analyst-and-wiki-models)
- [Interactive workspace preview](workspace-preview.html)
- [System architecture](#3-system-architecture)
- [Request, execution, and replay](#5-request-execution-and-replay)

Historical Stock Wiki references include the [design](stock-wiki-design.md),
[technical spec](stock-wiki-spec.md), and [architecture diagram](stock-wiki-architecture.html).

## Background deep dives

Start a worker with the updated code before queuing jobs. These commands return after enqueueing. The worker uses its configured model and `wiki_deep_dive_concurrency`.

```sh
# Queue all configured symbols for full rebuilds
uv run trading-r1 saas deep-dive --sweep --full

# Fully rebuild only existing unverified dossiers
uv run trading-r1 saas deep-dive --sweep --unverified

# Check only existing unverified dossiers using saved evidence
uv run trading-r1 saas deep-dive --sweep --verify-only

# Queue selected symbols for full rebuilds
uv run trading-r1 saas deep-dive --enqueue --full GESAN KCAER OBAMS
```

Use `--sweep` alone for the normal schedule rules. Sweeps require `wiki_deep_dive_enabled` and a configured symbol list. Use `--enqueue` with named symbols for automatic mode, `--full`, `--delta`, or `--verify-only`.

All background actions share one queue key per company. An existing job keeps its place and action. The queued count includes only newly accepted jobs. The worker rechecks verification status before starting an unverified-only rebuild.

## Foreground deep-dive verification

To check active dossiers using stored observations and source excerpts, run

```sh
uv run trading-r1 saas deep-dive --verify-only AKBNK THYAO
```

The command uses the deep-dive model without research tools. It skips verified versions and updates only the verification flag on the version reviewed. Missing evidence, a mismatch, or a newer version leaves the dossier unchanged. The command exits with a nonzero status if any requested dossier remains unchecked or fails review.

Without `--enqueue` or `--sweep`, named builds run in the foreground. Manual `--full` and `--delta` builds still force the requested mode.

## 1. Pilot experience and scope

The first pilot should answer whether teams return to Qua to produce and share source-backed company briefs. Recruit two or three teams that already do this work. Use a narrow source catalog and collect feedback on citation relevance, missing coverage, and how much editing analysts still do. Provision pilot workspaces through an operator and let workspace owners invite members.

| Area | Proposed pilot scope | Candidate expansion |
| --- | --- | --- |
| Research | Company questions and follow-ups in a saved session, progress with source discovery, cited report in the browser | Portfolio workflows, scheduled briefs, interactive clarification |
| Team | Workspace switcher, owner and member roles, invite and revoke, research visible to workspace members | Private sessions, finer permissions, enterprise SSO |
| Data | Approved public disclosures and market inputs, approved hosted model configuration, server-managed credentials | Private PDFs and OCR, tenant credentials, additional feeds |
| Output | Saved reports and authenticated Markdown downloads | PDF exports, email and Telegram delivery, billing |

The suggested visibility, roles, and provider configuration are product proposals. Confirm them before wiring the hosted defaults. Initial research uses the data the chosen sources reliably cover. Qua surfaces missing or stale inputs with dates and coverage, and preserves explicit provider failures. Borsa İstanbul requires a license for redistribution of its real-time data. Verify the intended use of each feed, including server-side retrieval, caching, derived outputs, display, and downloads, before opening the pilot. [Borsa İstanbul Data Distribution Agreement](https://www.borsaistanbul.com/en/data/data-dissemination/borsa-istanbul-data-distribution-agreement)

> [!IMPORTANT]
> **BIST pilot data-source viability:** `qua-r1` currently gathers BIST data via `borsapy` (unofficial TradingView, İş Yatırım, Hedef Fiyat, and recent KAP scraping) and web search via `ddgs` ([DuckDuckGo engine](../../trading_r1/tools/web/search_engines.py#L35)). Both are fragile from cloud datacenter IPs and unlikely to pass commercial redistribution review. Milestone A must confirm the approved hosted source stack (for example, IstFin for KAP disclosures and valuation ratios, a licensed delayed or end-of-day BIST price feed, and an approved search API) before wiring providers in Milestone C.

| Action | Workspace member | Workspace owner |
| --- | --- | --- |
| Read workspace history, citations, and reports | Yes | Yes |
| Start or retry research | Yes, within workspace limits | Yes, within workspace limits |
| Cancel a submitted run | Own runs | Any workspace run |
| Invite and revoke members, review workspace usage | Owner access required | Yes |

The first pilot can provision workspaces and set budgets through an operator workflow. Give members clear ownership and attribution on shared runs. Record membership, role, invite, and budget changes in an append-only `audit_events` log, and keep support access to customer content separately authorized.

## 2. What the web UI looks like

Use a research workbench. A persistent workspace label anchors the page, a compact left column lists recent sessions, the center gives the question and report room to read, and the right column shows sources and activity. A restrained accent identifies the primary action and selected session. Report headings are distinct from tool progress. Dates, units, and aligned numbers get consistent formatting.

```text
┌─────────────────────────────────────────────────────────────────────────────┐
│ Qua     Marmara Research ▾                                      Account ▾   │
├──────────────────┬─────────────────────────────────────┬────────────────────┤
│ + New research   │ Atlas Industrials         Completed │ Sources  Activity  │
│                  │                                     │                    │
│ Recent sessions  │ What changed after the latest       │ [1] Disclosure     │
│ › Company review │ quarterly disclosure?               │     Published date │
│   Prior brief    │                                     │                    │
│                  │ Summary                             │ [2] Price history  │
│ Settings         │ Findings and citations [1] [2]      │     Series as of   │
│                  │ Risks, gaps, and next questions     │                    │
│                  │                                     │                    │
│                  │ Ask a follow-up          [Run]      │                    │
└──────────────────┴─────────────────────────────────────┴────────────────────┘
```

| Screen or state | What the analyst sees and can do |
| --- | --- |
| Invite and sign-in | Accept a workspace invitation after sign-in. Land in the invited workspace. Show a recoverable state for expired invitations and revoked access. |
| New research | See the selected workspace, enter a question, and submit. Include a prompt example and a concise coverage label where it helps set expectations. Keep the draft when validation or admission fails. |
| Queued | Show the question, queued status, and cancel action. Let the analyst open another session or close the page. |
| Running | Show meaningful phases such as gathering sources and preparing the report. Stream safe progress and load discovered sources in the Sources rail via the run sources endpoint as they arrive. On connection loss, show **Reconnecting** as a connection state while preserving the last known run status. |
| Completed | Open the cited report with a short summary, material findings, risks, and gaps. Select a citation to focus its source entry. Show publication or market as-of dates, and provide an authorized Markdown download and follow-up composer. Prior completed turns remain readable above follow-ups in the same session. |
| Failed or interrupted | Show a plain reason, the progress and any partial sources recorded so far (via the run sources endpoint), and retry when eligible. Display partial progress as such. A provider or quota error gives the analyst an actionable next step. |
| Workspace settings | Owners can invite or revoke members and see usage against the workspace budget. The same membership rules apply when a teammate opens a copied report URL. |

On tablet, the session list can collapse behind navigation. On phone, place the report or progress in a single column, with sources and activity in tabs or a drawer. Use keyboard-operable source links, a visible focus indicator, and accessible status announcements at meaningful transitions. Switching workspaces updates the URL, aborts any active `fetch()` SSE stream, discards the previous workspace's client-side query cache, and clears stale drafts. Use pending UI only for actions in flight, and show final outcomes from the server state.

## 3. System architecture

```mermaid
flowchart LR
    Browser["Web app (SolidJS + Vite, same origin)"] -->|Sign in| IdP["Firebase Auth (email link)"]
    Browser <-->|"API + fetch SSE replay"| API["Hosted FastAPI app (separate factory, async SQLAlchemy)"]
    API -->|"One SQL transaction + short SSE reads"| PG["PostgreSQL (qua schema with RLS + dbos schema)"]
    Worker["DBOS worker (partitioned queue, cancel + token watchers)"] <-->|"Claim workflows, save events, evidence, reports"| PG
    Worker -->|"Model and market requests under egress policy"| Providers["Approved LLM and BIST data providers"]
```

| Component | Responsibility | Qua code to build on |
| --- | --- | --- |
| Same-origin web app | Workspace navigation, session history, research composer, run status, report, and evidence. Keep the API and SSE behind the same browser origin and consume streams with `fetch()`. | Reuse browser-safe event types and transcript concepts from [the TUI](../../tui/src/lib/events.gen.ts) and [`sseStream`](../../tui/src/lib/api.ts#L215). |
| Hosted FastAPI | Build a separate hosted app factory (`create_hosted_app()`) rather than mounting onto [the local service](../../trading_r1/service/app.py). Authenticate browser cookies, enforce CSRF, resolve membership, admit work, serve tenant data, and replay SSE in short DB reads. | Use [event framing](../../trading_r1/service/events.py#L24) as a reference; keep local loopback [`AuthMiddleware`](../../trading_r1/service/auth.py#L58) and local lifespan stores separate. |
| PostgreSQL | The `qua` schema holds tenant rows with RLS and replayable events. The `dbos` schema holds workflow and queue state. Enforce strict grants across `qua_migrator`, `qua_api`, and `qua_worker`. | Translate the persistence semantics of [session JSONL](../../trading_r1/runtime/session/store.py#L4) into tenant-scoped storage. |
| DBOS worker | Consume the partitioned research queue, load explicit workspace/run config and credentials, run the Python engine under cancellation and token/tool watchers, and persist progress and results. | Start with [`run_research`](../../trading_r1/research.py#L79), [`run_logged`](../../trading_r1/research.py#L168), and [registry assembly](../../trading_r1/assembly.py#L48). |
| Model and data providers | Supply inference and licensed data or public disclosures under deployment-managed credentials. Keep request budgets and network controls at the worker boundary. | Reuse [provider adapters](../../trading_r1/providers) and [market tools](../../trading_r1/tools/data/market) after source approval and global-read extraction. |

For the pilot, use a SolidJS browser client built with Vite so developers can share TypeScript types and pure helpers with the terminal UI. Serve the built frontend and API under one origin. In the hosted FastAPI app, use `sqlalchemy.ext.asyncio` with `psycopg` (v3) and bridge to synchronous `DBOSClient.enqueue_in_transaction` via `await conn.run_sync(...)` inside the same PostgreSQL transaction as `qua` writes. Version the `qua` schema through Alembic, pin the DBOS SDK, and run both Alembic and DBOS schema setup under a dedicated `qua_migrator` role. [Vite production build](https://vite.dev/guide/build.html), [Alembic migrations](https://alembic.sqlalchemy.org/en/latest/tutorial.html), [DBOS transactional enqueue](https://docs.dbos.dev/python/reference/client#enqueue_in_transaction)

Separate the local app from the hosted app explicitly: [the local app factory](../../trading_r1/service/app.py#L112) attaches loopback-only, no-`Origin` [`AuthMiddleware`](../../trading_r1/service/auth.py#L58) and starts a lifespan that opens local SQLite stores, the scheduler, Telegram inbound, and session sync. Hosted deployments run `create_hosted_app()` with Firebase email-link sessions, PostgreSQL repositories, and no local SQLite or background sync tasks.

### Codebase seams to extract for Milestone C

[Local turn orchestration](../../trading_r1/service/turns.py#L26) is only the outermost layer reaching process-wide state. Before running `run_research` inside a multi-tenant DBOS worker, extract these specific seams:

- **Credential and config injection:** Remove implicit `credentials.overlay()`, `runtime_config()`, and `get_profile()` reads from tools, providers, and runtime helpers so hosted runs inject explicit `ModelProfile`, `RuntimeConfig`, and credential mappings per run without mutating environment variables. Currently affected call sites: [istfin.py](../../trading_r1/tools/data/market/istfin.py#L81), [bist.py](../../trading_r1/tools/data/bist.py#L109), [tauric.py](../../trading_r1/tools/data/tauric.py#L145), [visit_reader.py](../../trading_r1/tools/web/visit_reader.py#L59), [visit_fetch.py](../../trading_r1/tools/web/visit_fetch.py#L179), [search.py](../../trading_r1/tools/web/search.py#L83), [research.py](../../trading_r1/research.py#L117), and [recorder.py](../../trading_r1/runtime/session/recorder.py#L104).
- **Global cache isolation:** Disable or tenant-scope existing process-global caches before multi-tenant execution: `REUSE` ([reuse.py](../../trading_r1/tools/data/reuse.py#L81), keyed only by credential hash), `borsapy`'s 900s process-global screener cache ([bist.py](../../trading_r1/tools/data/bist.py#L190)), and compaction failure counts `_failures` ([auto_compact.py](../../trading_r1/runtime/auto_compact.py#L27), currently keyed only by `session_id`).
- **Tool allowlist and policy decoupling:** Add an explicit tool allowlist to `build_tool_registry` ([assembly.py](../../trading_r1/assembly.py#L48)) to enforce the pilot's narrow source catalog, use `builtin_skill_registry()` instead of `default_skill_registry()` (no CWD or `TR1_SKILLS_DIR` scan), pass `memory=None`, keep `ask_user` disabled, and decouple `use_istfin` from `RunPolicy.INTERACTIVE` ([research.py](../../trading_r1/research.py#L137)) and `istfin-` session prefixes ([state.py](../../trading_r1/service/state.py#L92)).
- **Shared blocking thread pools:** [visit_fetch.py](../../trading_r1/tools/web/visit_fetch.py#L42) serializes all native `trafilatura`/`pdfplumber` parses through a 1-thread `_PARSE_POOL` with an uninterruptible 25s timeout, and [bist.py](../../trading_r1/tools/data/bist.py#L29) uses 4-thread pools. Size worker task concurrency and process counts around these pools so a slow parse or scrape in one workspace does not stall other workspaces.
- **Execution limits, no-disk recording, and report rendering:** Bind a PostgreSQL/no-disk `Recording` adapter (no JSONL or `.checkpoint.json` sidecar files on local disk), enforce per-run token limits (adapting `watch_tokens` in [runner.py](../../trading_r1/scheduler/runner.py#L45) with `metered()` in [usage.py](../../trading_r1/providers/usage.py#L30)) plus an explicit per-run tool-call limit, and decouple `ReportSnapshot` and `render_html` ([snapshot.py](../../trading_r1/report/snapshot.py#L162), [html.py](../../trading_r1/report/html.py#L30)) from `SessionStore` and Trading-R1 branding/links. Use an allowlisted Markdown renderer and safe links in the browser.

## 4. Data organization and origin

The [data model](data-model.md) defines entities, scoped keys, SQL constraints, state transitions, and retention. A **workspace** contains sessions. A **session** contains runs. A **run** records one submitted turn, including its question, chosen context version, outcome, and any retry lineage. **Only completed turns advance the session context**; failed, cancelled, and interrupted turns remain visible in UI history but never enter hosted model continuation context. Each run emits ordered allowlisted progress events, captures session-scoped structured evidence records (`e1`, `e2`), and records session-wide numbered bibliography sources (`[1]`, `[2]`). A completed run publishes one report with frozen citation and data snapshots.

| Data | Origin and authoritative record | How it is used |
| --- | --- | --- |
| Identity and access | Managed identity provider issues a verified issuer and subject. Qua owns workspace membership, soft-revoked roles, invites, and `audit_events`. | Workspace switcher, access checks, invite management, and access audits. |
| Research inputs and context | User question, completed-turn history, optional `decision_checkpoint` state, and server-selected policy stored under the workspace in `qua`. | Run detail and the worker's versioned inputs. |
| Bibliography sources and market/disclosure evidence | Approved provider or publisher. `session_sources` keeps session-wide numbered `[N]` links for `FetchCache`; `evidence_records` keeps `eN` structured tool payloads with `published_at` or `as_of`, `retrieved_at`, symbol or entity, units, and permissible excerpt or value. | Source rail, report citations, `## Data` tables, and replay of the original report. For time series, preserve currency, interval, and adjustment semantics. |
| Calculations and report | Qua compute tools and the hosted research engine. Store the tool and input evidence references (`inputs`) where needed to explain a result. | Cited report. Distinguish observed figures, estimates, and missing inputs. |
| Run events and usage | Worker emits allowlisted browser event payloads and records timestamps, token counts per profile when available, and quota reservation/settlement. | Progress, reconnect, operations, and workspace usage. Track unavailable usage as unknown and settle conservatively before reconciling. |
| Workflow execution | DBOS checkpoint and queue records in `dbos`. Use IDs and result references as workflow inputs and step outputs. | Worker recovery and operator diagnostics. Qua remains the source of user-facing run status. |

Keep citations tied to the report snapshot. A later fetch can create new evidence or append new numbered sources for a follow-up, while the older report retains the date and data it cited. Store event and retrieval timestamps as UTC instants and keep market trading dates in their original market calendar. Retention follows the workspace policy and feed rights. Start with run-scoped caches (with process-global `REUSE` and `borsapy` caches disabled or run-scoped). A shared cache for public reference data needs explicit entitlement and tenancy review. Keep private uploads and local history import as later work. When importing, use the session JSONL as the source and preserve PDF/IstFin sync exclusions where applicable. [BIST price routing](../../trading_r1/tools/data/pricing.py#L378), [IstFin disclosures](../../trading_r1/tools/data/market/istfin.py#L178), [session storage](../../trading_r1/runtime/session/store.py#L4), [PDF session privacy](../../trading_r1/state/session_documents.py#L16)

## 5. Request, execution, and replay

```mermaid
sequenceDiagram
    participant B as Browser (fetch SSE)
    participant A as Hosted FastAPI
    participant P as PostgreSQL (qua + dbos)
    participant W as DBOS Worker
    participant E as Providers

    Note over B,P: 1. Submit and admit
    B->>A: POST run (idempotency key)
    A->>P: BEGIN; lock quota + session; insert qua.runs; run_sync enqueue_in_transaction; COMMIT
    P-->>A: Committed run ID + workflow ID
    A-->>B: 202 Accepted (run ID, status URL, events URL)
    B->>A: GET /runs/{id}/events (fetch stream)

    Note over A,E: 2. Execute and stream progress
    W->>P: Claim queued run, set running, emit run_start
    par Engine execution
        W->>E: Model and market requests
        W->>P: Persist evidence, sources, allowlisted events
    and Watchers
        W->>P: Poll cancel_requested_at; monitor token and tool caps
    end
    A->>P: Short read query for new events (cursor > Last-Event-ID)
    A-->>B: SSE events (id = seq)
    W->>P: Commit report, sources, context_version, quota settle, slim done

    Note over B,W: 3. Cooperative cancellation
    B->>A: POST /runs/{id}/cancel
    A->>P: Set cancel_requested_at + DBOS.cancel_workflow
    W->>W: Cancel watcher cancels active asyncio Task
    W->>P: Commit cancelled state + conservative quota settle

    Note over B,P: 4. Reconnect with Last-Event-ID
    B->>A: GET /runs/{id}/events (Last-Event-ID: k)
    A->>P: Short read membership + events after k (or 410 if expired)
    A-->>B: Replay missed events, continue stream, close on slim done

    Note over P,W: 5. Worker crash recovery
    W->>P: Inspect qua.runs under lock on step entry
    P-->>W: Started attempt with no saved terminal outcome
    W->>P: Mark interrupted, settle quota once, never auto-rerun
```

1. **Admit.** FastAPI verifies the signed-in actor, CSRF token, and active workspace/session membership. In one PostgreSQL transaction (`qua_api` role, transaction-local tenant setting), it checks the idempotency key, lazily ensures and locks the workspace quota period row, locks the session, reserves quota, allocates the next `session_seq` and `run_id`, inserts the `queued` row into `qua.runs`, writes the initial queued event, and then calls `await conn.run_sync(lambda sc: client.enqueue_in_transaction(sc, ...))` onto a partitioned DBOS queue (`queue_partition_key=str(workspace_id)`). Inserting `qua.runs` before calling `enqueue_in_transaction` (which does not support `duplication_policy="return-existing"`) guarantees unique constraints guard DBOS admission:
   - Matching `(workspace_id, requested_by, request_key)` with the same payload fingerprint (`session_id`, normalized question, mode, and options) returns the existing run.
   - Matching `(workspace_id, requested_by, request_key)` with a changed payload returns `409` (`idempotency_conflict`).
   - A collision on the active-run-per-session partial unique index (`queued` or `running`) returns `409` (`session_busy`).
   [DBOS transactional enqueue](https://docs.dbos.dev/python/reference/client#enqueue_in_transaction)
2. **Prepare.** The worker claims the run under its workspace scope, checks `cancel_requested_at` before starting external work, sets `started_at` and `running`, seeds `EvidenceStore` after `sessions.next_evidence_num` and `FetchCache` from `session_sources`, and binds the no-disk `Recording` adapter. The DBOS workflow records only identifiers and small, safe references; keep orchestration deterministic and perform model, HTTP, clock, and database work inside steps. [DBOS architecture](https://docs.dbos.dev/architecture)
3. **Research and watch.** A coarse DBOS step runs `run_research` inside an `asyncio.Task` supervised by three guards: a cooperative cancellation watcher (polling `qua.runs.cancel_requested_at` or PostgreSQL `NOTIFY` every 1 to 2 seconds because `DBOS.cancel_workflow` only preempts at step boundaries), a token-budget watcher (adapting `watch_tokens`), and a per-run tool-call cap. The worker maps internal events through an explicit hosted allowlist and commits them in ordered batches under the run row:
   - **Allowed in pilot:** `run_start`, `phase`, `plan`, `source`, `record`, sanitized `tool_call` (tool name and safe argument summary), `tool_progress`, sanitized `tool_result` (status and `elapsed_s` only, stripping raw `result` text), `compaction`, safe `error`, and a slim terminal `done` (`{status, report_available, error_code}` without the full trajectory).
   - **Excluded in pilot:** `reasoning`, `ask_user`, `usage` (internal context meter), and per-token `token` deltas (omitted or coalesced into bounded chunks so `run_events` does not grow by thousands of rows per run).
   [Qua event contract](../../trading_r1/contract/events.py#L39), [DBOS workflow guarantees](https://docs.dbos.dev/python/tutorials/workflow-tutorial#workflow-guarantees)
4. **Publish and settle.** Before the research step returns a result reference, commit the report and frozen citation/data snapshots, new `session_sources`, updated `sessions.context_version` and optional `decision_checkpoint`, terminal run state, at-most-once quota settlement (`WHERE settled_at IS NULL`), and slim terminal `done` event in one idempotent transaction. Cancelled, failed, and interrupted runs preserve recorded progress and evidence but never advance `sessions.context_version`. Reconcile terminal DBOS errors against active `qua.runs` so failed work releases unused quota.
5. **Read and reconnect.** The web app opens a run by ID and consumes its SSE endpoint using `fetch()` streaming (matching [`sseStream`](../../tui/src/lib/api.ts#L215)) rather than native `EventSource` so the client can inspect HTTP `401`/`403` (revoked access) and `410` (expired event cursor) cleanly. The API rechecks membership, runs short read transactions per poll or wake-up (never holding a DB connection open across SSE idle waits; share one multiplexed PostgreSQL `LISTEN` connection per FastAPI process if notifications are enabled), streams committed events with sequence IDs, supports `Last-Event-ID`, bounds stream lifetime with periodic membership rechecks, and closes on the terminal `done` event. [SSE reconnect specification](https://html.spec.whatwg.org/multipage/server-sent-events.html#the-last-event-id-header)

### Recovery at the start and end of a research step

DBOS resumes at the last completed step. If a worker dies before the step records `running`, recovery can proceed. If the terminal result was committed before the DBOS checkpoint, recovery returns the saved outcome. If the attempt already started and has no saved terminal result, mark it **Interrupted**, settle its quota reservation once using reported usage or a conservative estimate, and return before making external calls. An explicit retry creates a linked run against the same `base_context_version`. When a newer completed turn changed `sessions.context_version`, return `409` (`context_advanced`) and prompt the analyst to submit against the current conversation. [DBOS recovery](https://docs.dbos.dev/production/workflow-recovery), [Qua decision checkpoint](../../trading_r1/runtime/checkpoint.py#L70)

### Hosted API surface

Paths below are relative to `/api/v1`. Workspace resources are always rooted at `/workspaces/{workspace_id}`. Return the same `404` visibility response for inaccessible and unknown object IDs. Validate request bodies and expose stable error codes: `session_busy`, `idempotency_conflict`, `quota_exceeded`, `context_advanced`, `cursor_expired`, and `provider_unavailable`.

| Request | Contract |
| --- | --- |
| `GET /workspaces` | List the actor's active memberships. |
| `POST /workspaces/{workspace_id}/sessions` | Create a session and return its ID; optionally accept `{question, request_key, mode}` to create the session and admit its first run atomically (preventing orphan empty sessions on quota denial). |
| `GET /workspaces/{workspace_id}/sessions` | Paginated recent workspace sessions. |
| `GET /workspaces/{workspace_id}/sessions/{session_id}` | Session metadata, `context_version`, and paginated run history. |
| `PATCH /workspaces/{workspace_id}/sessions/{session_id}` | Rename a session as any active workspace member; accept a trimmed 1-80 character `{title}` and record a `session_renamed` audit event. |
| `POST /workspaces/{workspace_id}/sessions/{session_id}/runs` | Accept question and request idempotency key. Return `202` with run ID, status URL, and event URL (`409` on `session_busy` or `idempotency_conflict`; `429` on `quota_exceeded`). |
| `GET /workspaces/{workspace_id}/runs/{run_id}` | Current status, cursor, safe error code/message, and authorized report/sources URLs. |
| `GET /workspaces/{workspace_id}/runs/{run_id}/events` | Ordered SSE with event IDs, keepalive, `Last-Event-ID` resume (`410 cursor_expired` if pruned), and slim terminal `done`. |
| `GET /workspaces/{workspace_id}/runs/{run_id}/sources` | List bibliography sources and sanitized evidence summaries captured by the run so far (available during `running`, `interrupted`, `failed`, and `completed`). |
| `POST /workspaces/{workspace_id}/runs/{run_id}/cancel` | Record durable `cancel_requested_at`, invoke DBOS cancel, and return current state. |
| `POST /workspaces/{workspace_id}/runs/{run_id}/retry` | Create a linked run with a fresh request key, subject to quota admission and `context_advanced` checks. |
| `GET /workspaces/{workspace_id}/runs/{run_id}/report` | Fetch the frozen report, citations, and data summary, or download its Markdown representation. |
| Workspace membership, invites, and usage routes | Owner-authorized invites, soft revocation, `audit_events`, and period usage summary. Accept invitations after validating identity and invite expiry. |

## 6. Isolation, cost, and operations

- **Identity, tenant scope, and DB roles.** Use a Firebase email-link login (disposable email domains rejected server-side) and secure, HTTP-only browser session cookies. Protect state-changing browser requests against CSRF. Resolve active membership server-side (`revoked_at IS NULL`). Scope every app query with transaction-local `SET LOCAL app.workspace_id` and PostgreSQL RLS. Enforce three distinct database roles: `qua_migrator` (schema migrations and DBOS DDL), `qua_api` (non-owner, no `BYPASSRLS`, `qua` DML plus narrow `USAGE`/DML grants on the `dbos` tables used by `enqueue_in_transaction` and cancellation, or a restricted `SECURITY DEFINER` wrapper), and `qua_worker` (non-owner, no `BYPASSRLS`, `qua` DML plus DBOS worker grants). Test pooled connection reuse between workspaces under real grants. [PostgreSQL row security](https://www.postgresql.org/docs/current/ddl-rowsecurity.html)
- **Provider access and output safety.** Store provider secrets in a deployment secret manager. Apply outbound network policy at the worker, including blocking private and metadata destinations for web fetches, and enforce response size and timeout limits. Render report text and citations as untrusted content. Keep raw tool payloads, model traces, prompts, and credentials out of public events and normal logs. Existing web checks have a DNS check-to-connect gap that worker-layer egress controls must cover. [Current web fetch guard](../../trading_r1/tools/web/visit_fetch.py#L102)
- **Capacity, quota unit, and spend.** Limit workspace admission and reserve budget before enqueue. Use a partitioned DBOS queue (`queue_partition_key=str(workspace_id)`) for global and per-workspace concurrency limits from Milestone B. Propose **token budgets** as the pilot quota accounting unit (matching [token metering](../../trading_r1/providers/usage.py#L30) and [job budget store](../../trading_r1/scheduler/store.py#L259)), noting that cancelled mid-flight provider calls report zero tokens in `usage.py` so cancelled/interrupted runs settle a conservative minimum estimate rather than zero; switch to monetary `micros` only after adding a versioned model rate-card table. Lazily initialize missing period rows from `workspaces.default_period_budget` (`INSERT ... ON CONFLICT DO NOTHING`) and settle once under `settled_at IS NULL`. [DBOS queue controls](https://docs.dbos.dev/python/reference/queues)
- **Deployment and recovery.** Start with staging and pilot environments, managed PostgreSQL backups, TLS ingress, a supervised worker with a stable executor ID, and versioned DBOS workflow registration. Apply application and DBOS migrations with `qua_migrator` credentials and preserve compatible workers for in-flight workflows during deploys. Rehearse worker restart, permanent executor loss, and restoring both schemas together. For multiple executors, choose an operator recovery procedure or Conductor based on the availability target. [DBOS recovery](https://docs.dbos.dev/production/workflow-recovery), [workflow upgrades](https://docs.dbos.dev/python/tutorials/upgrading-workflows)
- **Visibility, audits, and deletion.** Monitor queue age, incomplete runs, API errors, SSE reconnect rate, DB pool saturation, and consumption by workspace. Use run and workspace IDs in operational logs. Record access, invite, role, and budget mutations in `audit_events`. Set separate retention for progress, reports, DBOS history, and logs. Workspace deletion must stop new work, settle active work, and remove eligible records and artifacts under the approved retention and backup policy.

## 7. Implementation order and release gates

| Milestone | Work | Done when |
| --- | --- | --- |
| A. Product and data approval | Confirm audience, one repeatable workflow, permissions, approved BIST/search/LLM sources (replacing fragile scraping where needed), data retention, and pilot budget unit. Review the standalone workspace preview. | Pilot teams can describe when they would use it and which evidence makes the report useful. Source rights and model processing terms match that workflow. |
| B. PostgreSQL and DBOS slice | Add separate `create_hosted_app()` and worker entry points. Configure Firebase Auth for staging. Establish Alembic + DBOS migrations, three-role RLS grants, atomic submission via `run_sync` + `enqueue_in_transaction`, partitioned queue (`queue_partition_key`), cooperative stub cancellation, fixture quota reservation/release, and short-read `fetch()` SSE replay. | A committed submission survives API exit. Rollback leaves neither a `qua.runs` row nor a DBOS job and restores available quota. Replay returns one run (`idempotency_conflict` on changed payload; `session_busy` on concurrent session run). Cooperative cancel stops an active stub task and settles once. Two workspaces pass cross-tenant RLS/grant tests without DB connection leaks on SSE. |
| C. Real research and UI | Extract the Section 3 seams (credential/config injection, global cache isolation, tool allowlist, `use_istfin` decoupling, blocking pool sizing, no-disk `Recording` and `DecisionCheckpoint`, token/tool caps, and decoupled report rendering), wire the approved providers, and implement the SolidJS workspace views, `/sources`, and Markdown download. | A user can start, leave, reconnect, inspect live sources, and reopen the same cited report. Follow-ups use completed session context only. Fixture runs exercise quote dates, market units, source failure, and citation traceability. |
| D. Pilot hardening | Add budget enforcement, redaction, worker egress controls, status reconciliation, retention and deletion, metrics, and operational runbooks. | Worker kills before research, during research, and after result persistence each produce the expected state, one report at most, and correct quota settlement. Cross-tenant stream and download tests, revocation, and restore pass. |
| E. Invite teams and evaluate | Provision the pilot, capture structured feedback, reconcile provider usage, and review early behavior. | Decide whether to add scheduled delivery, private documents, more sources, or billing using observed demand, reliability, and cost. |

For milestone B, use a real disposable PostgreSQL instance and DBOS with a deterministic stub engine. Keep provider fixtures and all routine tests offline. Include concurrency tests for two submissions in one session (`session_busy`), idempotent repeat vs `idempotency_conflict`, two workspaces executing in parallel, a broken SSE connection (verifying DB pool connections return between waits), concurrent cancellation and completion, repeated finalization, and pooled connection reuse under `qua_api` / `qua_worker` grants. Before merging Milestone B, resolve why the existing `make test` suite stalled, and run `make test`, `make lint`, and `make smoke` (using `npm exec --yes --package=bun@1.4.4 -- make smoke` where Bun is not installed globally).

Review active workspaces, repeat research sessions, completed and interrupted runs, queue wait, elapsed time to report, provider cost per completed report, and whether analysts can verify material claims. Agree on pilot targets from baseline measurements instead of embedding thresholds in the implementation.

## 8. Decisions to confirm before building

| Decision | Proposed starting point |
| --- | --- |
| Initial audience and workflow | Invite-only BIST company research for small teams. Validate with the first pilot users. |
| Internal report visibility | Workspace members can see shared workspace research. Owners manage access. Confirm whether analyst-private drafts are required. |
| Approved BIST and search sources | Hosted credentials for one approved model path and a reviewed source catalog replacing `borsapy`/`ddgs` scraping where licensing or reliability requires. Agree on what user content providers may process and retain. |
| Quota accounting unit | Token budgets per workspace period for the pilot (conservative minimum on mid-flight cancel/interrupt) vs monetary `micros` backed by a versioned rate card. |
| Live progress granularity | Phase, plan, source, record, and sanitized tool events in `run_events` for the pilot (omitting per-token `token` deltas) vs coalesced token streaming. |
| Recovery and user retry | Interrupted provider attempts require an explicit retry against the same `context_version`. Test what recovery and restore time the pilot can tolerate. |
| Retention, scope, and budget | Set retention per data category, approve a budget per pilot workspace, and review how deletion interacts with backups and source rights. |

**First implementation PR.** Create `create_hosted_app()`, the three-role Alembic/DBOS schema setup, and the atomic submission + cooperative cancel + short-read `fetch()` SSE replay path with one deterministic stub workflow on PostgreSQL and a partitioned DBOS queue. Make atomic queue submission, tenant isolation, and worker recovery observable in staging. Wire in `run_research` after those boundaries and Section 3 seam extractions pass.
