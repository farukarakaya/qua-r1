# Qua SaaS data model and lifecycle

Use one PostgreSQL database with a `qua` schema for customer-facing data and the DBOS-managed `dbos` schema for workflow scheduling and checkpoints. A workspace is the isolation boundary for research. A session is a conversation within that workspace. A run is one submitted question and at most one execution of Qua's research engine. Its progress, evidence, bibliography sources, and final report each have a distinct lifetime.

**Proposed pilot policy.** Users can belong to multiple workspaces. Each membership has an `owner` or `member` role. Research is shared within a workspace. Confirm this visibility policy, the quota accounting unit, and the retention periods before accepting customer data.

## Where data comes from

| Origin | What Qua keeps | How it is used |
| --- | --- | --- |
| Managed identity provider | Stable issuer and subject, plus a display label | Identify the user. Qua memberships control workspace access. |
| Workspace members and owners | Questions, membership actions, and append-only `audit_events` | Start runs, manage access, and audit role or budget changes. |
| Hosted deployment configuration | Snapshot of the approved model and data-provider settings for each run | Give the worker a reproducible execution configuration. The deployment supplies current credentials through its secret store. |
| Market-data tools, disclosure sources, and approved web sources | `session_sources` keeps session-wide `[N]` bibliography entries (`url`, `title`, `published_at`, optional `evidence_id`); `evidence_records` keeps structured `eN` tool results with instrument, currency, basis, observation date, retrieval time, and provider. | Power the live Sources rail, preserve stable `[N]` numbering across follow-ups, ground report citations and `## Data` tables, and preserve explicit provider errors. |
| Model and compute tools | Report text, frozen citations and data summaries, derived evidence, and completed-turn continuation context (plus optional `decision_checkpoint` JSON) | Continue a session from completed turns only and render reports. Store engine-internal continuation data with restricted access. |
| Qua execution and DBOS | Qua run state, allowlisted progress events, and reserved/settled usage. DBOS stores its workflow state, partition keys, identifiers, and step outcomes. | Support recovery, authorized SSE replay, cost controls, and operator diagnosis. |

The pilot should store only data that the provider terms allow Qua to retain and display. Use an explicit provider allowlist and approved data scope. The current BIST price path supports split-adjusted daily, weekly, and monthly data in TRY. Preserve date, adjustment, and currency metadata alongside the numbers so a dated bar is distinguishable from a live quote. A configured provider failure surfaces as a typed error. [Current price routing](../../trading_r1/tools/data/pricing.py#L378), [BIST price path](../../trading_r1/tools/data/pricing.py#L451), [Evidence record](../../trading_r1/runtime/evidence.py#L45)

## Entities and relationships

The diagram shows keys and selected lookup fields. The table below adds write ownership and important payload fields. All names are proposed for the first hosted migration.

```mermaid
erDiagram
    USERS ||--o{ MEMBERSHIPS : joins
    WORKSPACES ||--o{ MEMBERSHIPS : grants
    WORKSPACES ||--o{ WORKSPACE_INVITES : issues
    WORKSPACES ||--o{ AUDIT_EVENTS : logs
    WORKSPACES ||--o{ WORKSPACE_QUOTA_PERIODS : budgets
    WORKSPACES ||--o{ SESSIONS : owns
    SESSIONS ||--o{ RUNS : contains
    MEMBERSHIPS ||--o{ RUNS : submits
    WORKSPACE_QUOTA_PERIODS ||--o{ RUNS : reserves
    RUNS |o..o{ RUNS : precedes_retry
    RUNS ||--o{ RUN_EVENTS : emits
    RUNS ||--o{ EVIDENCE_RECORDS : captures
    SESSIONS ||--o{ SESSION_SOURCES : numbers
    RUNS ||--o{ SESSION_SOURCES : discovers
    EVIDENCE_RECORDS |o..o{ SESSION_SOURCES : backs
    RUNS ||--o| REPORTS : publishes

    USERS {
        uuid id PK
        text identity_issuer
        text identity_subject
    }
    WORKSPACES {
        uuid id PK
        text name
        text state
        bigint default_period_budget
    }
    MEMBERSHIPS {
        uuid workspace_id PK, FK
        uuid user_id PK, FK
        text role
        timestamptz revoked_at
    }
    WORKSPACE_INVITES {
        uuid workspace_id PK, FK
        uuid id PK
        text token_digest UK
        timestamptz expires_at
    }
    AUDIT_EVENTS {
        uuid workspace_id PK, FK
        uuid id PK
        uuid actor_user_id FK
        text action
        text target_type
        text target_id
        jsonb metadata
        timestamptz created_at
    }
    WORKSPACE_QUOTA_PERIODS {
        uuid workspace_id PK, FK
        timestamptz period_start PK
        bigint budget_limit
        bigint reserved
        bigint used
    }
    SESSIONS {
        uuid workspace_id PK, FK
        uuid id PK
        bigint context_version
        bigint next_evidence_num
        jsonb decision_checkpoint
        timestamptz updated_at
    }
    RUNS {
        uuid workspace_id PK, FK
        uuid id PK
        uuid session_id FK
        uuid requested_by FK
        uuid retry_of_run_id FK
        timestamptz quota_period_start FK
        text workflow_id UK
        text status
        bigint base_context_version
        bigint session_seq
        bigint reserved_amount
        bigint settled_amount
        timestamptz settled_at
        text usage_status
        jsonb token_usage
        timestamptz cancel_requested_at
        timestamptz started_at
        timestamptz finished_at
    }
    RUN_EVENTS {
        uuid workspace_id PK, FK
        uuid run_id PK, FK
        bigint seq PK
        text kind
        jsonb data
    }
    EVIDENCE_RECORDS {
        uuid workspace_id PK, FK
        uuid session_id PK, FK
        text evidence_id PK
        uuid run_id FK
        jsonb provenance
        jsonb inputs
    }
    SESSION_SOURCES {
        uuid workspace_id PK, FK
        uuid session_id PK, FK
        int source_index PK
        text url
        text title
        timestamptz published_at
        text evidence_id FK
        uuid first_run_id FK
    }
    REPORTS {
        uuid workspace_id PK, FK
        uuid run_id PK, FK
        text body_markdown
        jsonb citations
        jsonb data_summary
    }
```

| Table | Contents and write ownership |
| --- | --- |
| `users`, `workspaces`, `memberships` | FastAPI records identity mappings, `default_period_budget`, and workspace access. `users` is unique on `(identity_issuer, identity_subject)`. Soft-revoke memberships by setting `revoked_at` (keeping the row so the composite FK from `runs(workspace_id, requested_by)` stays valid); re-inviting clears `revoked_at` while `audit_events` preserves the full timeline. Treat a workspace in deletion as inaccessible to member-facing routes and ineligible for new runs. |
| `workspace_invites` | Proposed owner-managed invitations. Store the digest of the single-use token, expiry, intended recipient or accepted identity rule, creator, and consumed time. Consume the invite, upsert `memberships`, and append `audit_events` in one transaction. |
| `audit_events` | Append-only workspace audit log for invites, membership grants/revocations, role updates, and budget updates. Readable by workspace owners and operators. |
| `sessions` | Creation and edit metadata, title, `context_version` for the latest completed model context, `next_evidence_num` (monotonic counter starting at `1` so `e1`, `e2`, ... never collide across retries), and nullable `decision_checkpoint` JSON (replacing local `.checkpoint.json` sidecars when enabled). Preserve the latest compaction summary and the last turn it covers if compaction is enabled. |
| `runs` | Submitted question, mode and safe profile snapshot, request key and payload fingerprint, `session_seq`, `base_context_version`, `retry_of_run_id`, `reserved_amount`, `settled_amount`, `settled_at`, `usage_status`, `token_usage` (per profile), and timestamps (`started_at`, `cancel_requested_at`, `finished_at`). Store completed continuation messages separately from browser-facing history. |
| `run_events` | Bounded, versioned, allowlisted browser event feed. Each record has a positive sequence number unique inside its run, an allowlisted `kind`, validated payload, and creation time. `seq` is the SSE event ID. Omit raw per-token `token` deltas in the pilot. |
| `evidence_records` | Structured tool results (`e1`, `e2`, ...) keyed by `(workspace_id, session_id, evidence_id)` with `run_id`, allowed argument/result fields, `provenance`, and `inputs` lineage references. Allocate `evidence_id` monotonically from `sessions.next_evidence_num` (covering all runs in the session, including failed, cancelled, and interrupted runs) so retries never collide on an earlier attempt's `e1`. |
| `session_sources` | Session-wide numbered `[N]` web and disclosure bibliography keyed by `(workspace_id, session_id, source_index)` with `UNIQUE (workspace_id, session_id, url)`. Preserves stable `[1]`, `[2]` numbers for `FetchCache.seed(...)` across follow-up turns independently of `#N`/`eN` data records. `evidence_id` is nullable (`MATCH SIMPLE` composite FK to `evidence_records`), matching `Citation.record` in [FetchCache](../../trading_r1/tools/web/cache.py#L24). |
| `reports` | One immutable publication per completed run, keyed by `(workspace_id, run_id)`. Store `body_markdown`, frozen `citations` (source index, title, authorized URL, `published_at` or `as_of`, optional `evidence_id`), and frozen `data_summary` (the `#N` / `eN` records for the report's `## Data` section). Render safe HTML on request. |
| `workspace_quota_periods` | Operator-set `budget_limit`, `reserved`, and `used` per `(workspace_id, period_start)`. Use integer amounts in one unit: tokens by default for the pilot (matching [token metering](../../trading_r1/providers/usage.py#L30)), or monetary `micros` backed by a versioned rate-card table if per-dollar billing is confirmed. |

Hosted UUIDs are generated by the service. Use a composite foreign key for any link between tenant-owned records, including a run's session, submitting membership, quota period, and retry parent. Include `session_id` in the retry, `session_sources`, and `evidence_records` links to keep them in the same conversation. Add a unique target key on `(workspace_id, session_id, id)` to support those links. Use a partial unique index on `(workspace_id, session_id)` over `queued` and `running` runs, a unique `(workspace_id, session_id, session_seq)` for history, and a unique `(workspace_id, requested_by, request_key)` for submissions. Add indexes for workspace session lists and run polling, with `workspace_id` first. [PostgreSQL foreign keys](https://www.postgresql.org/docs/current/ddl-constraints.html#DDL-CONSTRAINTS-FK), [Partial indexes](https://www.postgresql.org/docs/current/indexes-partial.html)

## Isolation and authority

- Resolve the signed-in user's identity at the API and require an active membership (`revoked_at IS NULL`) before querying workspace content. Let the workspace switcher read only the caller's active memberships and workspace labels. Resolve resource IDs within the authorized workspace on every read, write, and stream.
- Scope every app transaction to its workspace with transaction-local `SET LOCAL app.workspace_id`. Row-level security policies check it for reads and writes and deny access when scope is missing. Keep membership lookup narrowly scoped by actor so it can run before workspace selection. Define three PostgreSQL roles: `qua_migrator` (owns DDL and runs Alembic + DBOS migrations), `qua_api` (non-owner, no `BYPASSRLS`, `qua` DML plus narrow `USAGE` and DML grants on the `dbos` tables needed by `enqueue_in_transaction` and workflow cancellation, or a narrow `SECURITY DEFINER` wrapper), and `qua_worker` (non-owner, no `BYPASSRLS`, `qua` DML plus DBOS worker grants). Test pooled connection reuse with real grants and policies. [PostgreSQL row security](https://www.postgresql.org/docs/current/ddl-rowsecurity.html), [Transaction-local settings](https://www.postgresql.org/docs/current/functions-admin.html#FUNCTIONS-ADMIN-SET)
- Limit worker DBOS service privileges to the operations needed for its queue and workflows. Load the submitted run and its session in scoped app transactions. Pass IDs into DBOS and keep saved step outputs to references and sanitized outcomes, since starting a workflow and completing a step persist their inputs and outputs. Keep prompts, report text, transient model diagnostics, and provider secrets out of workflow metadata. [DBOS architecture](https://docs.dbos.dev/architecture)
- Preserve browser-visible history, model continuation context, provider usage, and operator diagnostics as separate views with their own permissions and retention. **Only completed turns advance `sessions.context_version` and enter hosted model continuation context.** This deliberately diverges from [local session storage's `_unfinished` harness note](../../trading_r1/runtime/session/store.py#L494) so `base_context_version` and explicit retries stay deterministic; failed, cancelled, and interrupted turns stay visible in UI history only. Hosted runs bind a PostgreSQL/no-disk `Recording` adapter and store `DecisionCheckpoint` in `sessions.decision_checkpoint` on completed turns rather than writing local files.

## What gets written during a run

| Operation | Database transaction and outcome |
| --- | --- |
| Submit | After authentication and active membership check, check `(workspace_id, requested_by, request_key)`. A repeat with the same payload fingerprint (`session_id`, normalized question, mode, options) returns the existing run; different inputs return `409 idempotency_conflict`. For a new submission, lazily ensure the current `workspace_quota_periods` row (`INSERT ... ON CONFLICT DO NOTHING` from `workspaces.default_period_budget`), lock the quota period and session (`SELECT ... FOR UPDATE`), confirm active-run and budget limits, allocate `session_seq` and `run_id`, increment `reserved`, insert the `queued` run and initial event into `qua.runs`/`qua.run_events`, and then call `await conn.run_sync(lambda sc: client.enqueue_in_transaction(sc, ...))` with `queue_partition_key=str(workspace_id)`. Inserting `qua.runs` before DBOS enqueue ensures unique constraint collisions roll back cleanly (`409 session_busy` on active-session index collision; reread on idempotency race). [DBOS transactional enqueue](https://docs.dbos.dev/python/reference/client#enqueue_in_transaction) |
| Start | The DBOS step uses a short transaction to claim the `queued` run (`FOR UPDATE`), checks `cancel_requested_at` before starting external work, sets `started_at`, `status = 'running'`, and durable `run_start`, seeds `EvidenceStore` after `sessions.next_evidence_num` and `FetchCache` from `session_sources`, and commits before any provider call. |
| Record progress and cancel | Persist new `evidence_records` (incrementing `sessions.next_evidence_num`) and `session_sources` before or in the same transaction as the allowlisted `run_events` that expose their IDs. Coordinate sequence numbers under the run row lock; do provider calls outside database transactions. Run a cooperative cancellation watcher (polling `cancel_requested_at` or PG `NOTIFY`) alongside per-run token and tool-call watchers around the engine `asyncio.Task`, because `DBOS.cancel_workflow` alone only preempts at step boundaries. |
| Complete | Finalize from an active run under lock (`FOR UPDATE` on run, session, and quota period). Guard quota settlement with `WHERE settled_at IS NULL`, release `reserved_amount` and add `settled_amount` to `used`, persist `reports` (markdown, frozen `citations`, `data_summary`), update `sessions.context_version` and optional `decision_checkpoint`, and commit terminal status and slim `done` event together. |
| Fail, cancel, or interrupt | Lock run and quota period, persist one terminal transition (`failed`, `cancelled`, or `interrupted`) and slim terminal `done` event, stop accepting progress, and settle quota once (`settled_at IS NULL`). Release `reserved_amount` and settle reported usage, or a conservative minimum estimate if an external call may have started and mid-flight cancellation reported zero tokens (`provider_usage` unknown). Never advance `sessions.context_version`. |

DBOS resumes from completed steps. With an entire research run as one coarse step, code inside that step can execute again after worker crash. On entry, inspect the `qua.runs` row under lock: a terminal run returns its saved outcome; a previously started run with no saved outcome moves to `interrupted`, settles its quota once, and returns before making external calls. Expected provider failures set `failed`. Reconcile DBOS terminal errors, cancellation, and exhausted recovery with active app runs. A cancellation request sets `cancel_requested_at` until either the cooperative watcher or terminal write resolves the race with completion. A user retry creates a fresh run, request key, and quota reservation. If `sessions.context_version` has advanced since the original run's `base_context_version`, return `409 context_advanced` and ask the user to submit against the current conversation. [DBOS workflow guarantees](https://docs.dbos.dev/python/tutorials/workflow-tutorial#workflow-guarantees), [DBOS recovery](https://docs.dbos.dev/production/workflow-recovery)

```mermaid
stateDiagram-v2
    direction LR
    [*] --> queued
    queued --> running
    queued --> cancelled
    queued --> failed
    running --> completed
    running --> failed
    running --> interrupted
    running --> cancelled
    completed --> [*]
    failed --> [*]
    interrupted --> [*]
    cancelled --> [*]
```

### Browser replay

The authorized SSE endpoint reads `qua.run_events` by `(workspace_id, run_id, seq)` in ascending order using short, bounded read transactions. Never hold a PostgreSQL connection or transaction open across an idle SSE wait: poll at bounded intervals or multiplex PostgreSQL `LISTEN/NOTIFY` over one shared connection per FastAPI process. On reconnect via `fetch()` streaming, resume after `Last-Event-ID`; if the cursor predates retained events, return `410 Gone` (`cursor_expired`) so the client reloads the run, sources, and report snapshot. Commit the slim terminal `done` event in the same transaction as the terminal run state so the client drains the stream and stops. Bound stream lifetimes and recheck workspace membership (`revoked_at IS NULL`) periodically so a revoked member loses access immediately. [Qua event contract](../../trading_r1/contract/events.py#L39), [Current SSE framing](../../trading_r1/service/events.py#L24)

## Retention, export, and growth

- Agree retention windows separately for progress events, published reports, evidence and sources, continuation context, `audit_events`, and aggregate usage. `run_events` can expire before the report as long as `reports` (`citations` and `data_summary`), `session_sources`, and permitted `evidence_records` remain available. Store only timing, IDs, and safe error categories in operational logs.
- For deletion, first disable access and new work for the target workspace, then cancel or settle active workflows before purging associated data. Apply approved retention to both `qua` records and DBOS workflow metadata through supported interfaces. Rehearse restoring both schemas together with executors paused; reapply deletions and reconcile active runs before allowing provider access. [DBOS workflow deletion](https://docs.dbos.dev/python/reference/client#delete_workflow)
- For approved local history imports, read the authoritative JSONL session log and reconstruct completed turns, `evidence_records`, `session_sources`, and `reports` while preserving order. Record an import manifest and reconcile counts and rendered output before customer access. Leave sessions with restricted document or sync policies outside a general importer until their handling is approved. [Local session format](../../trading_r1/runtime/session/store.py#L4), [PDF sync exclusion](../../trading_r1/state/session_documents.py#L16)
- Add scheduled runs as another producer of the same tenant-scoped `runs` rows and DBOS workflows. Use a unique `(workspace_id, job_id, occurrence)` key to prevent duplicate logical runs. When uploads are approved, add tenant-scoped document metadata and private object storage with authorized, time-bounded download links. Apply OCR and report artifact retention to those objects and their derived text. [Existing scheduler deduplication](../../trading_r1/scheduler/store.py#L4)
