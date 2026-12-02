# Trading-R1 manual

Each command takes `--help`, which also lists the less common commands and options.

## Commands

| Command | Does |
|---|---|
| `trading-r1 [QUESTION]` | Open the terminal. `--profile NAME`, `--mode MODE` |
| `trading-r1 serve` | Run the backend alone, in the foreground |
| `trading-r1 export ID` | Write a report. `--format pdf\|md\|html`, `-o FILE`, `--send CHANNELS` |
| `trading-r1 docs add PATH [PATH ...]` | Send new PDFs (or directories of PDFs) to the OCR model and save transcripts locally |
| `trading-r1 sessions list`, `delete ID` | Your sessions; delete one here and its copy in your account |
| `trading-r1 channels add KIND`, `list`, `test NAME`, `remove NAME` | Your channels |
| `trading-r1 jobs add`, `list`, `run ID`, `runs ID`, `remove ID` | Your scheduled reports, and what each run did |
| `trading-r1 secrets set NAME`, `list`, `delete NAME` | Stored keys, passwords and tokens |
| `trading-r1 daemon install`, `status`, `logs`, `uninstall` | The background service |
| `trading-r1 sync status`, `on`, `off`, `pull [ID]` | Session sync; `pull` gets a session back from your account |

`sessions`, `jobs` and most of `sync` need a running backend: the terminal's, the service, or
`trading-r1 serve`.

## Copy transcript text

Drag across text in the transcript and release to copy the highlighted passage. Use **Copy answer**
from the `/` palette to copy the full latest answer with the keyboard. Both require a terminal that
allows OSC 52 clipboard writes.

## Settings

Open **Settings** from the palette.

| Setting | Does | Default |
|---|---|---|
| Verification | Check the report's figures against the records and recompute the worked-out ones. Takes about twice the time and tokens. | off |
| Source review | Check the report against its sources. Ignored when Verification is on. | off |
| Default mode | The mode the app opens in. | auto |
| Auto-compact | Compact the context before it fills the model's window. | on |
| Show reasoning | The model's thinking in the transcript. | on |
| Tool details | `brief` shows a tool call's values; `full` shows every argument by name. | brief |
| Side panel | The plan, data records and sources beside the transcript. | on |
| Also save as Markdown, HTML page | Files saved beside a report's PDF. | Markdown on, page off |
| Session sync | Copy your sessions to your Tauric account. | on |
| Remembered notes… | View or delete what the agent has noted about you. | |

## Import research PDFs

```bash
trading-r1 secrets set OPENAI_API_KEY
trading-r1 docs add ~/Downloads/report.pdf ~/Downloads/another-report.pdf
```

`docs add` needs no running backend. It sends the **entire PDF** in one request per new file
using the dedicated `gpt-ocr` profile. That profile defaults to OpenAI and `gpt-6.1-luna`;
it does not use your selected chat or web reader model. `--model` overrides the OCR model for
this import. To configure it persistently, edit `profiles.gpt-ocr` in `providers.json` or set
`TR1_GPT_OCR_MODEL`. If you set `TR1_GPT_OCR_BASE_URL` to another endpoint, supply its own
`TR1_GPT_OCR_API_KEY`; the default OpenAI key is not forwarded. Only import documents you
can share with the OCR endpoint. Each PDF must fit the 20 MiB file limit and the model's input
and output limits. The importer does not set an output-token cap. See [custom OCR endpoints](docs/custom-model-endpoints.md#pdf-ocr-uses-a-separate-endpoint)
for API requirements.

The command prints the path to `~/.trading-r1/docs/<sha256>.json` (under `TR1_HOME` if set). Pass
files or directories to scan recursively, and use `--workers N` to control concurrency (default 4).
The JSON contains a whole-report summary and numbered Markdown pages, including tables where the
model could read them. Both come from the same request. Re-adding identical bytes reuses the local
copy, even if the file was renamed. Older transcripts remain readable without a summary, and
`--backfill-summaries` generates or refreshes summaries from saved page text without uploading the
PDF again. Failed or incomplete responses are not saved or retried automatically. The original PDF
is unchanged.

### Use imported reports in research

Open the `/` palette, select **PDF access…**, then choose **Enable PDFs**. You can do this before
the first question in a new session or between turns in an existing one. Ask a research question
such as “Which Turkish stocks have the strongest analyst recommendations?” The agent receives a
short filename preview, uses `search_docs` to find relevant reports and summaries across the
local library, then uses `read_doc` to read and cite selected pages. Check material figures
against the original PDF because OCR can misread tables and numbers.

The selected model receives the preview and any summaries or page text returned by those tools.
Enabling PDFs permanently stops uploads for that session. Any turns already synced remain in
your account. Choose **Disable PDFs** under **PDF access…** between turns to stop new searches
and reads. Earlier excerpts and citations stay in the transcript. The setting is saved for when
you resume.

API clients can read the setting with `GET /sessions/{id}/pdfs` and change it with `PUT` at the
same path using `{"enabled": true}` or `{"enabled": false}`. New `docs-` IDs default to PDFs on;
all others default to off. Reusing a deleted PDF session ID starts with PDFs off and uploads still blocked.

## Reports, channels and jobs

`TR1_REPORTS_DIR` changes the reports folder. When the PDF cannot draw a report's text, the report
is saved as an HTML page.

```bash
trading-r1 channels add telegram
trading-r1 channels add email --preset gmail --to me@example.com   # asks for the app password
trading-r1 channels add folder --path briefs
trading-r1 channels test telegram
trading-r1 export SESSION_ID --format pdf -o report.pdf            # or md, html; --turn N
trading-r1 export SESSION_ID --send telegram,email
```

For Gmail, turn on 2-Step Verification and make an app password in your Google account. Other
providers take `--host`, `--port` and `--username`.

```bash
trading-r1 jobs add --name "Morning brief" --every weekdays --time 08:00 --tz America/New_York \
    --prompt "What moved my watchlist overnight? NVDA, AAPL, MSFT." --deliver email,telegram
trading-r1 jobs add --name "Weekly review" --every week --weekday fri --time 17:00 \
    --prompt "Review my portfolio's week." --deliver email
trading-r1 jobs list
```

`--cron` takes any five-field expression, and `--at 2027-01-04T08:00:00-05:00` runs once.
`--profile` and `--mode` pin the model and mode. Jobs run unattended, so they cannot ask you a
question.

## Session sync

Sync is on by default with a Tauric key, whichever model you use: your sessions, with their
questions, model requests and responses and tool results, are copied to your account at
`api.tauric.ai`. Turn it off under *Settings > Session sync* or with `trading-r1 sync off`.

## Borsa İstanbul market data

From a source checkout, launch with `uv run trading-r1`. This uses
our pinned borsapy build with reporting-group cache keys and Istanbul corporate-action dates.
The public PyPI borsapy build is not supported for this adapter. Ask for `XIST:THYAO` or
`THYAO.IS` in the price tools. borsapy uses TradingView for daily OHLCV in TRY, excluding
the current Istanbul calendar date. Weekly
and monthly bars are resampled; intraday bars are not available. Stock closes are split-adjusted
only, so returns exclude cash dividends. Do not use borsapy's `Adj Close` as total returns:
its cash dividends are in the original per-share units, including before bonus issues.
Tauric continues to serve U.S. stocks and other existing instruments; failed BIST requests
do not switch providers.

For BIST quotes, use `data.market.quotes`. For recent KAP company disclosures, use
`data.market.news` with the qualified symbol. These are official disclosures, not general
press coverage or a historical news archive. Use `XIST:<name>` in symbol search to look up
BIST companies. Known indices such as `XIST:XU100` also support daily price history.

`data.market.foreks_news` reads the public Foreks RSS feed. It returns recent Turkish market
headlines and a short summary, not full text. The feed covers roughly the last 12 hours, has no
sentiment or event tags, and matches a BIST ticker only when the article mentions the exact
ticker. The hosted default assumes a single-user deployment; showing Foreks content to third
parties needs a redistribution license.

`data.market.bist` serves BIST company profiles, financial statements, dividends, capital
changes (including paid rights), holders, analyst targets, expected filing windows, KAP
disclosure text, and index constituents. Use `dataset="corporate_actions"` for dividends and
capital changes in one call. Malformed events fail the request rather than returning a partial
history. For example, request
`symbol="XIST:THYAO", dataset="income_statement", cadence="quarterly"`. For disclosure text,
pass `dataset="disclosure"` and the numeric `disclosure_id` without a symbol. Financial statement
line items are as reported by İş Yatırım, not normalized SEC data. For banks, select
`financial_group="UFRS"`; bank-format cash flow is not available. Expected filing windows
are not confirmed earnings release dates. The Tauric equity tools direct qualified BIST
requests to the BIST tools instead of querying Tauric.

Use `data.market.bist_screen` to rank the full BIST screening universe (or specify an index).
Pass a non-null `next_cursor` as `cursor` within the same research turn to read the next unseen
page from that capture. The filters, sort and page size stay fixed. `returned_total` counts
unique rows already returned; `unseen` counts remaining matches, not rejected companies.
`captured_at` is when Qua captured the result, not the upstream data date. A cursor can expire
after newer captures or when the turn ends. To start a new screen, omit the cursor.

Market cap and 3-month average volume are in USD millions. Net margin and net income growth
are forecasts, so verify them before relying on them. A failed filter or sort metric fails the
screen. Failed display-only requests are listed under `unavailable_metrics`.

Use `data.macro.turkey` for TÜİK CPI, CBRT funding cost (not the policy rate), CPI-based REER
(2025=100), gross FX reserves excluding gold, TRY deposit and loan rates, and indicative Turkish
USD sovereign Eurobond ask yields. Set the CBRT key with `trading-r1 secrets set EVDS_API_KEY`,
or set `EVDS_API_KEY` in the backend environment (for example, in a `.env` file loaded by your
launcher). Without a key the tool returns CPI and Eurobonds only; custom `evds_codes` require a
key. Use `view="series"` for monthly history.

Use `data.market.bist_sectors` to compare BIST price indices in TRY and USD against BIST 100.
Returns exclude cash dividends and use shared dates. FX beta measures sensitivity to changes in
USDTRY; it is not a forecast or a company's balance-sheet FX exposure.

For Turkish stock portfolios, the `bist-portfolio` skill uses macro and sector data to frame a
full-universe screen and compares USD portfolio risk against BIST 100. Use daily bars for cross-market baskets. If any symbol fails,
the whole basket fails. Alignment matches dates, not closing times, and leaves prices in their
listing currencies. Use `calc` to divide aligned TRY levels by `USDTRY=X` before optimizing.
A valid TRY FX close is kept even if the rest of the candle is invalid. An invalid close fails the
request. No prices are filled in.

### Use IstFin alongside borsapy

Set `ISTFIN_API_KEY` on the backend (or use `uv run trading-r1 secrets set ISTFIN_API_KEY`),
then launch the terminal with `uv run trading-r1` and ask your question. New ordinary chats
include IstFin alongside borsapy and Tauric when the key is configured. These chats have
archive sync off from the first turn, even if you never call IstFin.
Without a key, new chats keep the usual settings. Resuming a chat preserves its original policy.
PDF sessions also include IstFin whenever the key is configured and remain excluded from sync.
Scheduled jobs and Telegram turns do not gain IstFin tools.
API clients can `POST /sessions` and pass the returned `id` to `/research` for the same default.

| Tool | Example request | What it returns |
|---|---|---|
| `data.market.istfin_news` | `symbols=["THYAO.IS"], types=["FR"]` | One page of KAP filings with UTC publication times and a cursor. Date filters use Istanbul days. |
| `data.market.istfin_disclosure` | `disclosure_id` from a search result | KAP content blocks, correction flags and attachment links. Attachments are not downloaded. |
| `data.market.istfin_ratios` | `symbol="XIST:THYAO", metrics=["pe","pb"]` | Daily valuation multiples with the reporting period and source used on each day. |

For current BIST 100 members, call `data.market.bist` with `symbol="XIST:XU100"`,
`dataset="index_components"`, and `limit=100`. This uses borsapy and returns symbols and
names, not official weights or a membership date. IstFin's index reference data requires a
separate agreement with Borsa İstanbul and is not available through Qua.

History and quotas depend on the subscription. IstFin is never a price or backtest feed here:
its historical bars can be unadjusted across bonus issues. borsapy still serves BIST price
history and structured corporate actions. Failed requests do not switch providers.

Use an IstFin session for personal research only. The selected model receives the data it
reads; the session is logged locally but is not synced to Tauric. Like other chats, it can
read and save personal preferences in shared notes. Keep market data out of those notes.
Settings > Remembered notes lets you view or delete notes, not turn memory on or off.
Do not share licensed data in exported reports or channels. See [IstFin's terms](https://api.istfin.com/yasal/kullanim-kosullari).

## Discover new equity ideas

Ask Qua to use the `discovery` skill for a trend or market. For US research, supply a ticker
list or identify a dated universe. For example: “Use discovery to look for a cyclical turn
among these US stocks: MU, WDC, STX. Compare plausible earnings with what each price implies
and tell me what would disprove each idea. No weights.” For BIST, start from a full-market
screen or a narrower capture.

`core.record_discovery` saves dated `watch`, `pass` and `eligible` decisions as session evidence.
`eligible` means ready for a later portfolio review, not a buy signal. A later verdict for the
same capture or US list updates the counts without overwriting the earlier record. Read old
records with `evidence`. For a US list, returned means membership was supplied, not that every
name had usable data. The records follow the session's existing PDF, IstFin and sync rules.
They are not shared memory.

## Your data and keys

- `trading-r1 secrets set` and the key forms store keys in `~/.trading-r1/credentials.json`, and
  `trading-r1 daemon install` copies supported keys (including `EVDS_API_KEY`) from the shell
  to that store; non-secret settings go in `~/.trading-r1/daemon.env`. Only you can read these
  files, but your own processes and any backup tool that copies the folder can too.
- Sessions, notes and settings are plain files under `~/.trading-r1/`. Each research turn records
  the backend's Git revision and whether its checkout had changes at startup, when known. Loaded
  skills include a SHA-256 hash of the full recipe file, including its required tools.
- The backend listens on `127.0.0.1` by default, and every route but its liveness check needs a
  bearer token, kept in a file only you can read. Do not expose it to a network you do not trust.
- The agent can read web pages and call the data API on your behalf, and sends what it reads to
  the model you selected.
- Reports go to your channels through those services (your mail provider, Telegram). With `reply`
  on, the private chat paired with your Telegram bot can ask the agent questions.

## Hosted BIST research

Hosted research can use `data.market.bist_dossier` for a company's profile, financial
statements, holders, corporate actions, recent KAP events, and valuation ratios when
IstFin is enabled. The dossier reuses exact requests from a shared cache and refreshes
missing or stale data within a bounded wait. It reports freshness and refresh errors.
KAP filings can invalidate cached statements or corporate actions. The dossier
includes any provider notes about corporate actions, including explanations for missing rows.

Wiki news ingestion reads headlines and excerpts from configured RSS feeds and news
sitemaps over HTTP. The default feeds are Foreks news and its news sitemap, Bloomberg HT,
AA Ekonomi, OilPrice and CNBC-e. For Foreks article links it also reads the article page
once to match companies and KAP IDs in the full text. It stores only the first 800
characters. You can remove `wiki_news_fetch_bodies` and `wiki_article_model_profile` from
existing configurations. Feeds previously crawled in full are refreshed from RSS on
the first successful poll.

The Catalyst Radar runs on `wiki_radar_cron` (Europe/Istanbul) after the morning and
evening news cycles. `data.market.news_radar` searches its active multi-week themes,
fresh 72-hour catalysts, and stored news. Set `wiki_radar_model_profile` to use a
separate model. A null value uses `wiki_model_profile`.

## Configuration

### YAML configuration

Copy [qua.example.yaml](qua.example.yaml) to `qua.yaml` and edit only the keys you need. Select it with `--config qua.yaml` or `TR1_CONFIG`:

```sh
uv run trading-r1 --config qua.yaml
uv run trading-r1 --config qua.yaml serve
uv run trading-r1 --config qua.yaml --env-file .env saas dev
```

`saas dev` runs migrations, the API, and the worker with dev auth. In production, run `saas migrate`, `saas api`, and `saas worker` separately.

| YAML section | Configures |
|---|---|
| `env` | Paths, terminal profile (`TR1_PROFILE`), logging, and credential references |
| `profiles` | Named analyst, `reader`, wiki, and OCR models (inline alternative to providers JSON) |
| `runtime` | Generation, retries, compaction, fetching, local scheduler, and delivery limits |
| `saas` | PostgreSQL, API/Firebase sign-in, tools, DBOS queues, and wiki feeds/schedules |

Precedence is `built-in defaults < legacy JSON < YAML < .env < exported shell variables`; CLI `--profile`, `--host`, and `--port` override file settings. The terminal loads `.env` only with `--env-file`, while `saas` commands load `./.env` by default when `--env-file` is omitted. Move non-secret settings out of `.env` if you want YAML values to take effect.

Use `${NAME}` for required env vars or `${NAME:-fallback}` for defaults; relative paths resolve against the YAML file directory. Invalid YAML, duplicate keys, and unknown fields fail fast without echoing secret values. For hosted runs, `saas.per_run_timeout_s` and `saas.per_run_tool_limit` override `runtime.limits`. Saved UI preferences, channels, and schedules stay in their existing stores. Restart processes after config changes.

### Environment and existing JSON files

Keys are read from the environment, then from `~/.trading-r1/credentials.json`. Settings, channels
and model profiles are in the same folder (`TR1_HOME` moves it).

Use `uv run trading-r1 -e .env` to load a file before the terminal and its backend start.
For a standalone backend, use `uv run trading-r1 -e .env serve`. Variables already exported
in the shell take precedence. A backend that is already running keeps its startup environment.

```dotenv
TR1_HOME="$HOME/.qua-r1"
QUA_MODEL=your-model-id
QUA_REASONING_EFFORT=medium
OPENAI_BASE_URL=https://your-endpoint.example/v1
```

| Variable | Does |
|---|---|
| `TR1_PROFILE` | The model to start on |
| `QUA_MODEL` | The `gpt` backbone model when `TR1_GPT_MODEL` is unset |
| `QUA_REASONING_EFFORT` | Reasoning effort for the `gpt` backbone (`none`, `minimal`, `low`, `medium`, `high`, `xhigh`) when `TR1_GPT_REASONING_EFFORT` is unset |
| `OPENAI_BASE_URL` | The endpoint for `gpt` and `gpt-reader` when they have no profile-specific URL |
| `TR1_REPORTS_DIR` | The reports folder |
| `TR1_SKILLS_DIR` | One more folder of skills |
| `TR1_PORT` | The backend's port |
| `TR1_VLLM_BASE_URL` | Your vLLM server's address, such as `http://gpu-box:8000/v1` |
| `TR1_<NAME>_BASE_URL`, `TR1_<NAME>_MODEL`, `TR1_<NAME>_API_KEY`, `TR1_<NAME>_REASONING_EFFORT` | One model's address, model, key and reasoning effort |

To add a model, give it a profile in `~/.trading-r1/providers.json`:

```json
{"profiles": {"my-qwen": {"extends": "vllm", "base_url": "http://gpu-box:9000/v1",
                          "reader_profile": "my-qwen"}}}
```

Profiles with their own address send no key unless they name one (`"api_key_env": "MY_KEY"`). Those
that extend a hosted profile keep its key, so name the key they should send. For a standalone
gateway profile and a ready-to-copy example, see [Custom model endpoints](docs/custom-model-endpoints.md).

## Adding a skill

Skills are `SKILL.md` files that tell the agent how to do a kind of work with its tools. Put one in
`./skills/my-recipe/SKILL.md` under the folder you start from, or in `TR1_SKILLS_DIR`. Skills with a
built-in's name replace it.
