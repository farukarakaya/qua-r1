---
name: bist-deep-dive-update
description: "Incrementally delta-update an existing cached BIST structural deep dive using only newly published KAP filings, financial statements, and material disclosures without redoing prior multi-year research."
tags: [bist, turkey, equity, deep-dive, update, delta, filings]
domain: equity
requires_tools:
  - data_market_bist
  - data_market_bist_corporate_actions
  - data_market_quotes
  - data_market_prices
  - data_market_news
---

# BIST structural deep-dive delta update

Update an existing cached structural company dossier when a new quarterly financial report or material KAP disclosure arrives, without wasting turns redoing unchanged multi-year history.

## Workflow

1. **Scope the delta.**
   - Read the supplied existing structural dossier (sections, watch triggers, and `as_of_period`) and the list of new events since `as_of_commit_seq`.
   - Identify exactly which sections could be affected (for example: a new quarterly `FR` updates recent operating margins, cash conversion, net debt, and dividend coverage; a dividend or M&A `ODA` updates capital allocation and payout; a regulatory change updates the structural bear case).

2. **Inspect ONLY the new filings and footnotes verbatim.**
   - Pull updated structured statements (`data_market_bist` `cadence="quarterly"` or `data_market_bist_dossier` if available) and open only the new material KAP disclosures (`data_market_istfin_disclosure` when available, else `data_market_bist` `dataset="disclosure"` or `search`).
   - When a new PDF attachment is present, use `visit(..., query="...")` in Turkish to jump straight to the new segment, cash-flow, debt, or footnote pages and read them verbatim with `visit(..., pages="...")`.
   - Do not re-fetch older annual reports or external regulator PDFs unless a new filing restates prior periods or materially shifts the structural bear case.

3. **Grade prior watch triggers and verify comparability.**
   - Explicitly test every prior watch trigger against the new numbers (confirmed, broken, or still pending).
   - Keep accounting-basis hygiene strict: state period span (3M/6M/9M/FY), currency, and TMS 29 purchasing-power basis before updating any comparison.
   - Run every derived ratio, margin change, cash-conversion figure, and break-even through `calc`.

4. **Update affected sections and keep live valuation out.**
   - Preserve verified multi-year facts and prior `#page=N` sources for unchanged sections; revise only what changed, and record a concise 1-sentence `change_summary` of what moved since the prior version.
   - Keep ephemeral share prices, current P/E or EV/EBITDA multiples, and target prices out of the cached structural sections so live queries always price the stock fresh.
