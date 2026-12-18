# BIST disclosures and valuation

Local and hosted research use public KAP data and Qua calculations on demand.
No IstFin API key is required. The old `saas.enable_istfin` setting is ignored.
If you restrict `allowed_tools`, replace each retired name with its equivalent.
The same names with underscores work in wire allowlists.

| Retired | Current |
| --- | --- |
| data.market.istfin_news | data.market.kap_news |
| data.market.istfin_disclosure | data.market.kap_disclosure |
| data.market.istfin_ratios | data.market.bist_ratios |

KAP member searches use inclusive Istanbul dates. With qualified symbols the
default is 30 days and the maximum is 92. Market searches cover at most two
days. Filters use native disclosure types and Turkish title or summary text.
Repeat the same query and dates with the returned cursor for the next page.
Coverage is bounded. Read the detail to verify updates and corrections.
An unknown flag stays null.

Multi-year report archives are available through `data.market.kap_reports`:
`financial` (up to 10 years of `Finansal Rapor` filings via `byCriteria`,
preserving original filings and corrections), `activity` (`FAR`), `governance`
(`KYUR`), `sustainability` (`SUR`), `dividend_policy` (`KDP`), and `valuation`
(`DEG`).

The ratio tool requests historical TRY market values (PD) from İş Yatırım and
discovers the required multi-year financial reports via KAP subject search. It
uses a cutoff of 18:15 Istanbul time. The default window is 120 calendar days
with up to 60 observations. A request can span at most 366 days. It supports
calendar-year TRY corporate, bank (`banks_role_*`), finance/leasing/factoring
(`finance_role_*`), insurance (`insurance_role_*`), brokerage
(`general_role_310003`), and holding (`holding_role_*`) reports in `TL`,
`1.000 TL`, and `1.000.000 TL` scales, preferring consolidated filings over
standalone when both exist. Interim trailing figures rebase the prior annual
statement strictly point-in-time using only the prior fiscal year-end equity
disclosed inside the current interim balance sheet. Financial firms omit
enterprise multiples. Missing or incompatible values stay null. Missing history
and unsupported reports produce an explicit error. Do not interpret a missing
multiple as zero.

Hosted tools write through to the stock wiki. Filtered tool results do not
mark a company's whole history fresh. Previously retrieved KAP disclosure bodies
and attachments stored in `source_revisions` are reused on subsequent
`data.market.kap_disclosure` and `data.market.bist_ratios` calls without
re-fetching from KAP. Dossiers refresh recent disclosures and ratios on demand.
Scheduled bulk refreshes skip both, including jobs queued before the switch.
Scheduled deep dives do not enable these public tools. There is no automatic
fallback to IstFin.

## Offline validation

The following commands are separate from live research. The validation tools read only
the PostgreSQL schema `wiki_validation`. The importer uses the wiki tables, event
keys and revision logic in that separate schema. It never writes to the hosted wiki.
Use a disposable local PostgreSQL database and set `QUA_VALIDATION_DATABASE_URL`
in the process environment. The validation user needs permission to create a schema.
Keep credentials and provider responses outside the repository.

### KAP

The [borsapy branch](https://github.com/farukarakaya/borsapy/tree/feat/kap-disclosure-snapshots)
adds `kap_disclosures`, `kap_disclosure` and `kap_attachments`. Company filters
and ID cursors operate on the available company pages. Pagination cannot extend
the source history. The existing Ticker methods still work.

Save the original Turkish results HTML and individual disclosure HTML. Run
these commands at the repository root, substituting local filenames.

```sh
uv run --locked python -m scripts.bist_snapshots companies THYAO.html NTGAZ.html
uv run --locked python -m scripts.bist_snapshots detail 1691844 1691844.html
uv run --locked python -m scripts.bist_snapshots query data.market.kap_news \
  '{"symbols":["NTGAZ.IS"],"types":["FR"],"start":"2026-11-01","query":"finansal"}'
uv run --locked python -m scripts.bist_snapshots query data.market.kap_disclosure \
  '{"disclosure_id":1691844}'
uv run --locked python -m scripts.audit_kap NTGAZ.html --istfin ntgaz-reference.json
```

For market validation, save the Turkish member search JSON array and every
unfiltered IstFin NewsOutput page for exactly the same dates. Supply the pages
in cursor order from the first through the final page. Verify the capture has
no gaps because NewsOutput omits the incoming cursor.

```sh
uv run --locked python -m scripts.audit_kap members.json --members ist-00.json ist-01.json
uv run --locked python -m scripts.bist_snapshots members members.json
```

Member results use KAP disclosureType for both type and event_type and retain
disclosureClass as disclosure_class. Import member results before details to
preserve the native type. See the [comparison results](kap-feasibility.md).

Imports commit in groups of 100 and checkpoint the input digest and offset in
the same transaction. Rerun an interrupted import with the same inputs. Run
one importer at a time. Import lists before details. Repeated IDs across
companies must agree. A new revision of an ID preserves earlier sources.
Full-text search uses the Turkish dictionary and Istanbul dates. For HTML alone, filters
match either the raw KAP class (type) or the event classification (event_type).
Unknown update and correction answers remain null. Import details to recover
explicit answers that are absent from company lists. Continue
with the same query and its returned cursor. All results represent partial
coverage. A missing disclosure body produces an explicit error.

### Valuation inputs

Extract a standalone filing object from a supported saved KAP statement.

```sh
uv run --locked python -m scripts.bist_snapshots filing 1691844 1691844.html \
  --basis 2026-09 --sector industrial
uv run --locked python -m scripts.bist_snapshots filing 1691844 1691844.html \
  --basis 2026-09 --sector industrial --comparative
```

Supply the verified monetary basis for the statement. Interim KAP filings
restate prior-year comparatives to the current period purchasing power, so give
each restatement vintage its own basis string. The calculator matches basis
strings and does not rebase figures. Use a common basis only for genuinely
comparable numbers. The extractor handles calendar-year
TRY financial tables with the recognized KAP roles. It uses attributable
earnings and equity for consolidated statements, operating profit plus
depreciation and amortization for EBITDA, short, current and long borrowings
less cash equivalents for net debt, and basic earnings per share from
continuing operations as `eps`. Missing components stay null.

Add `--comparative` to read the prior-period income column of the same
statement. It checks the prior period header, sets the prior year period end,
keeps the current filing publication time, adds `#comparative` to the source
and leaves balance-sheet fields null because the prior balance-sheet column
belongs to a different date. It carries the income fields including `eps`.
Include it to supply the prior annual and interim comparatives that trailing
calculations require.

Assemble a JSON snapshot for one symbol. This synthetic example illustrates
the format. Supply all filings and revisions available for the requested closes.

```json
{
  "symbol": "TEST.IS",
  "filings": [
    {
      "period": "2025-12-31", "published_at": "2026-02-24T19:00:00+03:00",
      "source": "annual-report", "scope": "consolidated",
      "basis": "2025-12", "sector": "industrial",
      "earnings": 100, "equity": 500, "sales": 800, "ebitda": 200,
      "net_debt": 50, "eps": 1
    }
  ],
  "capital": [
    {
      "Date": "2025-01-01", "published_at": "2024-12-27T12:00:00+03:00",
      "Capital": 100, "nominal_try": 1, "treasury_shares": 0, "source": "capital-notice"
    }
  ],
  "closes": [
    {"at": "2026-02-25T18:15:00+03:00", "unadjusted_try": 10, "source": "raw-close"}
  ]
}
```

Use post-action Date and Capital from verified capital changes with the
corresponding nominal value and treasury shares. Alternatively supply
`effective`, `shares`, `published_at` and `source` for an absolute outstanding
share count. Include all intervening actions. Prices must be unadjusted TRY
closes at the actual market cutoff. The existing split-adjusted price tool
cannot supply this input directly.

The calculator selects the latest visible revision per period at each close.
Interim trailing amounts require the prior annual and prior comparable YTD
figures with matching basis, scope and sector. It does not rebase inflation
figures automatically. Financial firms omit enterprise multiples. PEG derives
trailing basic EPS from cumulative `eps` the same way and requires positive
growth against the prior year period. A later statement's comparative column
restates earlier periods under the latest share basis. Rerun with revised
inputs and all affected closes to recompute those days. Previously imported
days outside the input remain.

```sh
uv run --locked python -m scripts.bist_snapshots calculate inputs.json
uv run --locked python -m scripts.bist_snapshots query data.market.bist_ratios \
  '{"symbol":"TEST.IS","metrics":["pe","pb","evSales","evEbitda","peg"]}'
```

Add `--reference ratios.json` to the query with a saved IstFin RatiosOutput
for the same symbol, days and metrics. Review missing dates, null mismatches,
reporting periods and differences above 1% of the reference magnitude.
See [the KAP audit](kap-feasibility.md).
