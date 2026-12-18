# Validate BIST data from snapshots

Production routing stays unchanged during comparison. The validation tools read only
the PostgreSQL schema `wiki_validation`. The importer uses the wiki tables, event
keys and revision logic in that separate schema. It never writes to the hosted wiki.
Use a disposable local PostgreSQL database and set `QUA_VALIDATION_DATABASE_URL`
in the process environment. The validation user needs permission to create a schema.
Keep credentials and provider responses outside the repository.

## KAP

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

## Valuation inputs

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
No comparison authorizes automatic cutover. See [the KAP audit](kap-feasibility.md).
