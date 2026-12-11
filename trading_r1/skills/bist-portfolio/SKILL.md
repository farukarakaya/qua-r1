---
name: bist-portfolio
description: "Rank BIST stocks or construct a Turkish equity portfolio. Screen across BIST, verify fundamentals and governance, and compare USD risk against BIST 100."
domain: portfolio
tags: [bist, turkey, portfolio, fx, usd, screening]
requires_tools:
  - data_macro_turkey
  - data_market_bist_sectors
  - data_market_rates
  - data_market_bist_screen
  - data_market_bist
  - data_market_aligned_prices
  - data_market_prices
  - data_market_bist_corporate_actions
  - data_market_quotes
  - compute_portfolio_backtest
  - compute_portfolio_compare
  - compute_risk_correlation
  - compute_portfolio_decomposition
  - compute_portfolio_optimization
---

# BIST stock ranking and portfolio construction

1. **Scope the mandate.** Use the objective, currency, horizon, and drawdown tolerance already
   given. If a missing preference could change eligibility, ranking order, or allocation, ask a
   focused question. For example, clarify whether income, growth, or performance against BIST 100
   takes priority when they favor different stocks. For research-only rankings, show conditional
   results if they resolve the ambiguity. Ask for the BIST share of total wealth only when
   assessing the wider portfolio. Always report USD portfolio risk. For existing holdings, load `portfolio-review`
   for its sale gate, cash ledger, staging, and income comparison rules.
2. **Frame the macro regime and sector rotation.**
   - Call `data_macro_turkey`, `data_market_rates` (matched-tenor US Treasury hurdle), and
     `data_market_bist_sectors` (start with `period="1y"`; add a 3-year check if window
     sensitivity matters). If EVDS is unavailable, state what is missing and keep the regime
     call conditional. Load `data_market_sectors` or `data_market_prices` (`CL=F`, `EURUSD=X`)
     only when they could change energy, aviation, or euro-exporter sizing.
   - Read sector FX betas as empirical sensitivity, not proof of hedging: above 0.7 suggests
     stronger historical lira-depreciation pass-through, below 0.3 weaker.
   - Test both regimes against the readings (flag sharp FX reserve drops or funding-rate shifts):
     - **Orthodox disinflation (rising REER, costly credit):** can squeeze TRY-cost exporters
       (XTEKS, autos, appliances) and leveraged domestics; test cash-rich tech (XUTEK),
       pricing-power retail (XTCRT) or telecom (XILTM), and (when financials are in scope)
       insurers (XSGRT) or banks (XBANK) once NPLs peak.
     - **Inflation or FX shock (falling REER, reserve pressure):** can hurt banks and
       net-short-FX domestics; test hard-currency or offshore earners (contractors, bottlers,
       refiners in XKMYA) and exporters with FX revenue and predominantly TRY costs.
     Verify margins, FX debt, and pricing power before applying either hypothesis.
   - Compare annualized USD equity scenarios with similar-tenor Turkish USD Eurobond ask yields
     (flagging sovereign credit risk and missing quote timestamps) and US Treasury yields. Treat
     the real TRY deposit rate as a separate ex-post TRY hurdle.
3. **Screen the universe before selecting.**
   - **TMS 29 vs nominal financials:** Exclude BRSA-nominal banks and non-TMS-29 insurers from
     TMS 29 industrial and commercial rankings, and explain the comparability gap. Show eligible banks
     and insurers in a separate nominal section or portfolio sleeve.
   - Apply the user's index and sector restrictions to every screen. For an investable portfolio,
     clarify uncertain eligibility when it would change the shortlist. With no index restriction,
     run `data_market_bist_screen` across BIST. Before applying a position-based liquidity floor,
     ask for an approximate position size if unknown. Express the position in USD millions and set
     `avg_volume_3m_usd_min` to roughly 10x to 20x that amount. For research-only rankings without a position size, report average
     trading volume and flag thinly traded names. Use a positive `pe_min` or `ev_ebitda_min`
     for profitable-stock screens. Do not rely only on `sort_by="market_cap_usd"`.
     Shortlist on liquidity, reported profitability, and trading multiples. Rank prospective
     returns only after building an independent valuation from verified fundamentals.
     Set `limit=100` on broad screens and follow `next_cursor` until `unseen=0` unless the
     mandate bounds coverage. Report matched, returned, and unseen counts per screen, distinct
     tickers returned, and how many were examined. Briefly account for any screened name with
     `market_cap_usd > 1000` or `avg_volume_3m_usd > 10` (USD millions) that is excluded,
     watchlisted, or unexamined.
   - When eligible, run a dedicated **small/mid-cap operating-company screen** (e.g. `market_cap_usd_min=30`,
     `market_cap_usd_max=750`, positive `ev_ebitda_min`/`ev_ebitda_max`, `roe_min`, `pe_min`)
     without forecast-only filters. Consider a small/mid-cap allocation when it fits the user's
     objective and liquidity needs. Do not reject post-2021 IPOs
     solely to keep a 5-year window, and do not exclude a sector only because it lagged.
4. **Verify the shortlist (keep research lean).** Narrow candidates before pulling filings. Use
   `data_market_quotes` for fresh price and FX context, and reserve web `search`/`visit` for tax
   rules, unusual news, and primary-source gaps (usually up to 4 searches and 4 visits, using
   3 to 6 plain keywords without `site:`).
   - **Cached structural deep dives (finalists only):** Once narrowed to finalists, when
     `data_market_bist_deep_dive` is available (hosted wiki), call it in parallel for those
     finalists before running web searches or PDF visits. Where `available=true`, reuse the cached
     multi-year history, earnings-quality checks, structural bear case, watch triggers, and pinned
     `[N]` citations, inspect only material `new_events_since`, and recompute live prices, FX,
     multiples, and shareholder-return scenarios fresh with `calc`. Do not call it on the full
     unfiltered screen.
   - **Statements and cash flow:** Verify figures and periods with `data_market_bist`
     (`cadence="quarterly"` for the latest quarter; `financial_group="XI_29"` for TMS 29
     industrials; `financial_group="UFRS"` for bank income statements and balance sheets, noting
     İş Yatırım omits bank cash flow). Distinguish cache freshness from financial-period freshness
     (`period_freshness`, `filing_lag_note`, and `refresh_errors` in `data_market_bist_dossier`).
     Never cite structured feed lag behind a newer KAP `Finansal Rapor` as a late company filing.
     When a dossier shows a newer KAP financial report, mixed statement periods, or statement
     refresh errors, reconcile against the newer filing (`data_market_bist` with
     `cadence="quarterly"`, `data_market_istfin_disclosure`, or primary sources) before using
     older statements to justify a trim, sell, or ranking change; if still unresolved, report it
     as a data gap and keep the action conditional. Filter out GYO and holding-company fair-value
     revaluation noise here by checking operating cash flow less capex (with period and material
     one-offs), not headline ROE or P/E alone.
   - **Governance:** Dossier events only cover recent items. For finalists, check the latest
     annual audit opinion, key notes, board oversight, related-party transactions, and material
     legal, customs, or regulatory disputes. When IstFin is available, filter a dated range with
     `data_market_istfin_news` (using `types`/`query` or higher `limit` before paginating
     `next_cursor`) and read key filings via `data_market_istfin_disclosure`. Without IstFin,
     use `data_market_news` with `data_market_bist` (`dataset="disclosure"`) or web search. Cite
     filings read and dates covered. For governance-sensitive rankings, move finalists with a
     material concern or unresolved check to a watchlist (or state if none qualify).
   - **Value, dividends, FX, and tax:**
     - Show a shareholder-return scenario per finalist using dated prices and a common horizon,
       currency, FX scenario, and dividend treatment. For EV-based cases, subtract projected net
       debt and material minority interest from exit EV to get equity value; for P/E, use exit
       EPS and exit multiple. Estimate earnings or cash flow from company filings and guidance,
       and justify the discount rate or multiple with market data. Use `calc` to compare the
       implied share price and dividends with today's price, and give base and downside returns.
       Leave returns unquantified where the inputs cannot support a defensible estimate.
     - Do not cite `data_market_bist_screen`'s stale `dividend_yield` as current yield. Use
       `ttm_dividend_yield` from `data_market_bist_dossier` or `data_market_bist`
       (`dataset="corporate_actions"`). Check payout coverage, ex-dates, capital changes, and
       recurring vs special payouts; mark unknown payouts unknown, not zero.
     - Report material net FX positions and hard-currency revenue share from primary filings
       when available (flagging large net short FX balances; if missing after one primary lookup,
       state the gap). For spendable-income projections, clarify whether the investor withdraws
       or reinvests dividends. Before estimating after-tax returns, confirm tax residency and
       investor type if unknown, then verify applicable rules, exceptions, and treaties against
       current official guidance. Label estimates gross when tax inputs are missing.
       State FX spreads and commissions separately.
5. **Compare historical USD risk.** Fetch the full window of daily closes with
   `data_market_aligned_prices` for candidates, `USDTRY=X`, and `XIST:XU100`. Use canonical
   `XIST:` keys throughout. For rankings, batch if there are over 18 stocks, repeating FX
   and XU100. Label dropped bars, different quote times, and shorter windows for recent IPOs.
   Convert TRY closes to USD in one `calc` call using evidence references and pointwise
   division by USD/TRY. Use `compute_portfolio_compare` for rankings and reuse the USD holding
   closes for correlation and allocation. Keep FX and benchmark series outside the holdings.
   BIST closes are split-adjusted and exclude cash dividends.
6. **Evaluate weights and joint risk (portfolios only).**
   - Before proposing weights, clarify any unknown limits on single stocks or sectors, cash
     reserves, or rebalancing frequency that would change the allocation or its risk.
   - Call `compute_risk_correlation` on holding USD closes and report key pairwise correlations.
   - Call `compute_portfolio_optimization` (`method="risk_parity"` or another justified long-only
     baseline) with USD holding closes, `periods_per_year`, and `risk_free_annual` (`t_bill_rate`).
   - Run `compute_portfolio_decomposition` on the proposed weights and a baseline (risk-parity
     or equal-weight) with the same prices and `periods_per_year`. Report capital weights and
     risk contributions; if you quote `decomposition`'s `annual_return`, label it as an
     arithmetic annualized mean (use `cagr` for compound annual return).
   - **Backtest the allocation once.** Get the benchmark's daily dates for the same full
     window from a separate `data_market_prices` call. Pass those dates as `calendar_dates`
     to `compute_portfolio_backtest`. Chain `dates`, `series` as `prices`, `per_symbol` as
     `price_metadata`, and `periods_per_year` from the aligned basket. Pass `price_currency="TRY"`,
     `reporting_currency="USD"`, `fx_symbol="USDTRY=X"`, and `price_benchmark="XIST:XU100"`.
     Supply the actual holding and cash weights, annual USD cash rate if applicable, and
     rebalancing rule. Put all requested windows in the same call. Reuse existing matching
     evidence on follow-ups and chain it without expanding price or wealth arrays.
   - **When historical dividends are requested**, fetch the holding basket and full window
     once with `data_market_bist_corporate_actions`. Chain its `dividends` into the backtest.
     Verify payout dates, amounts, and share adjustments against KAP when required. Use
     `accept_provisional_dividends=true` only when the user accepts a provisional estimate.
     Reuse the price and dividend evidence together only if they share the same split basis.
     Refresh both when a later capital action may have changed that basis.
     An empty feed does not establish zero payout. Review buybacks through KAP separately.
     Continuing holders receive no cash from a repurchase. Never add current yield to past
     returns. Compare dividend-reinvested performance against a verified total-return
     benchmark on the same date and currency basis.
   - Report the actual dates, pricing and reinvestment assumptions, gaps, and hindsight
     and survivorship bias. Use the backtest's computed drawdown and dates. If alignment or
     USD math fails, withhold quantitatively sized weights.

## Report focus

For rankings, explain the order via valuation, governance, and prospective returns alongside the
USD risk window and `XU100` comparison, flagging missing inputs. For portfolios, tie sector
weights to macro evidence and verified fundamentals. Reserve dollar allocation tables for
explicit sizing requests, showing dated TRY quotes, USD/TRY rate, target weights, USD sizes
(via `calc`), risk shares, and what evidence would change sizing.
