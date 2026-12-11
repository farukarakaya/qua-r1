---
name: consensus-check
description: "Summarize forward EPS and revenue estimates, the rating spread, and the reported earnings record, and corroborate operating expectations against recent company guidance."
tags: [equity, estimates, consensus, analyst]
domain: equity
requires_tools:
  - data_equity_estimates
  - data_equity_earnings
---

# Consensus check

What the Street expects for a name, and whether recent news supports it.

## Workflow

1. **Consensus snapshot.** `data_equity_estimates` for trailing and forward EPS,
   the next report's EPS and revenue estimate, analyst counts, and the strong-buy to
   strong-sell spread.
2. **Track record.** `data_equity_earnings` for the reported EPS and revenue of recent
   quarters (growth on the year before) and the next report's date. Past consensus estimates,
   surprises and estimate revisions are not available from the tools.
3. **Direction.** `search` + `visit` for recent, authoritative coverage of estimate changes,
   rating changes by firm and the latest guidance. Ground each specific claim in a page you
   read, and say that the revision trend comes from the web, not the tools.
4. **Report.** The consensus earnings expectation, the rating skew, the reported trend, and
   what the coverage says about which way estimates are moving.

## Principles

- Label consensus earnings as expectations and give the coverage count when available.
- Pair the tool's consensus numbers with what changed recently; a stale consensus and
  a fresh guidance cut tell different stories.
- Attribute web-sourced specifics to the page you read; mark anything you couldn't
  confirm as unverified.
