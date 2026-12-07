---
name: bist-portfolio
description: "Rank BIST stocks or construct a Turkish equity portfolio. Screen the full BIST, verify company fundamentals and governance, and compare USD risk against BIST 100."
domain: portfolio
tags: [bist, turkey, portfolio, fx, usd, screening]
requires_tools:
  - data_macro_turkey
  - data_market_bist_sectors
  - data_market_rates
  - data_market_sectors
  - data_market_bist_screen
  - data_market_bist
  - data_market_aligned_prices
  - data_market_quotes
  - compute_risk_correlation
  - compute_risk_drawdown
  - compute_portfolio_decomposition
  - compute_portfolio_performance
  - compute_portfolio_optimization
---

# BIST stock ranking and portfolio construction

## Workflow

1. **Scope the mandate.** Establish the return currency, horizon, tolerable drawdown and
   dividend vs growth preference, and state assumptions where needed. For sizing, establish
   the BIST sleeve's share of total wealth and ask about inputs that would change the sizing.
   Report USD historical risk even if the investor also tracks TRY. For existing holdings,
   load `portfolio-review` and follow its sale gate, funding and income comparison workflow.
2. **Frame the macro regime and sector rotation.**
   - Call `data_macro_turkey` for TÜİK CPI, CBRT weighted funding cost (not the policy rate),
     REER and FX reserve trends, TRY deposit and loan rates, and Turkish USD sovereign ask yields.
     Call `data_market_rates` for the matched-tenor US Treasury hurdle if not already available.
     If EVDS is unavailable, state which inputs are missing and keep the regime call conditional.
   - Call `data_market_bist_sectors` (start with `period="1y"`) for USD and TRY leadership,
     excess USD return, USD drawdown, and FX beta. As rough guides, betas above 0.7 suggest stronger
     historical TRY return sensitivity to lira depreciation, and below 0.3 suggest weaker
     sensitivity. Neither proves FX hedging or a stock's exposure. Use a 3-year check if window
     sensitivity matters. Add `data_market_sectors` for US sector leadership, or
     `data_market_prices` for `CL=F` and `EURUSD=X`, only when they could change energy, aviation,
     or euro-exporter sizing.
   - Before screening, compare both regimes against the readings. **Orthodox disinflation with a
     rising REER and costly credit** can squeeze TRY-cost exporters in textiles, autos and appliances
     and leveraged domestics. Test cash-rich tech (XUTEK), float-earning insurers (XSGRT), pricing
     power in retail (XTCRT) or telecom (XILTM), and banks (XBANK) once NPLs peak. **An inflation
     or FX shock with falling REER and reserve pressure** can hurt banks and net-short-FX domestics.
     Test hard-currency or offshore earners and exporters
     with FX revenues and predominantly TRY costs. Check margins, FX debt, and pricing power
     before applying these hypotheses.
   - If `data_market_news_radar` is available, use it for gaps in recent policy coverage and verify
     the underlying sources. Flag sharp FX reserve drops or funding-rate shifts. Use
     `view="series"` on `data_macro_turkey` when the monthly path matters.
   - For USD return scenarios, compare annualized equity returns with similar-tenor indicative
     Turkish USD Eurobond asks and US Treasury yields. Note the sovereign credit risk and the lack
     of Eurobond quote timestamps. Treat the real TRY deposit rate as a separate ex-post TRY hurdle.
3. **Pre-commit ranking rules, then screen before selecting.** Before calling
   `data_market_bist_screen` for a ranking request, commit `decision.ranking_contract` via
   `update_plan` with the screening buckets, sort keys, tie-breaker, overlap handling, diligence
   budget, required checks (`audit_opinion`, `related_party`, `contingencies`, `cash_flow`), and
   comparable `return_spec` (dated starting prices, FX scenario, horizon, dividend treatment, and
   explicit EV-to-equity net-debt bridge). Immediately after screening, update
   `decision.ranking_contract.promoted_tickers` with the exact tickers selected by the committed
   rule before opening dossiers. Run `data_market_bist_screen` with no index restriction first
   so small- and mid-caps compete with BIST 30 names. Size the 3-month USD liquidity floor to
   the mandate. For example, 10x to 20x a $12,500 position implies
   `avg_volume_3m_usd_min=0.125` to `0.25`, in USD millions per day. For rankings without
   position sizes, state the liquidity filter and why it fits the mandate. Set a positive P/E or
   EV/EBITDA floor for profitable-stock screens. Do not rely only on
   `sort_by="market_cap_usd"`, which ranks smaller names last. On universe screens, follow
   `next_cursor` until `unseen=0` unless the mandate explicitly bounds coverage. Report
   `total_matched`, cumulative `returned_total`, `unseen` and the number actually examined.
   For every screened name with `market_cap_usd > 1000` or `avg_volume_3m_usd > 10`, rank it,
   give a reason for rejecting or watchlisting it, or list it as unexamined. Both fields are in
   USD millions.
   - Run a dedicated **small/mid-cap operating-company screen** (e.g. `market_cap_usd_min=30`,
     `market_cap_usd_max=750`, positive `ev_ebitda_min`/`ev_ebitda_max`, `roe_min`, `pe_min`)
     **without** forecast-only filters (`net_margin_min`, `net_income_growth_min`,
     `upside_potential_min`), which are missing for most uncovered small-caps.
   - Check operating cash flow after screening. For GYOs and holding companies, check whether
     fair-value revaluations drive headline ROE or P/E and whether EV/EBITDA is meaningful.
   - For high-risk, maximum-return mandates, actively consider a **core + small/mid-cap growth
     satellite** rather than defaulting to an all-mega-cap list. Do not reject strong post-2021
     IPOs solely to keep a 5-year aligned window; note any shorter sub-window separately. Show
     the cutoffs, coverage, and which screened small/mid-caps were evaluated and kept or passed.
4. **Verify finalists before ranking.** Narrow the screen to candidates worth checking. Start
   with `data_market_bist_dossier` when available, and use `search_docs` and `read_doc` if imported
   reports are available. Seek primary sources for gaps, including filing attachments that contain
   the audit opinion or relevant notes. Use `data_market_quotes` for current price and FX.
   - **Statements.** Use `cadence="quarterly"` when verifying the latest quarter with
     `data_market_bist`. Use `financial_group="XI_29"` for TMS 29 industrial and commercial
     statements. Use `financial_group="UFRS"` for bank income statements and balance sheets.
     İş Yatırım does not provide cash flow for that bank dataset. Keep BRSA-nominal banks out of
     TMS 29 rankings and rank banks separately only when explicitly requested.
   - **Governance.** Read the latest available annual audit opinion, relevant financial notes and
     subsequent material filings through the research date. Check ownership and board oversight,
     related-party transactions, and material unresolved legal, customs or regulatory matters.
     The dossier's recent headlines are leads. When IstFin is available, search a dated range with
     `data_market_istfin_news`, check coverage and follow `next_cursor`, then open relevant
     filings with `data_market_istfin_disclosure`. Otherwise use `data_market_news` for recent KAP
     filings and `data_market_bist` with `dataset="disclosure"` and the numeric `disclosure_id`
     for their text. Search KAP or the web for older material filings and missing attachments.
     Cite the filings actually read and report the dates covered and any findings. Record each
     finalist's required checks in `decision.ranking_contract.candidates` as `passed`,
     `material_concern`, or `unresolved` with the filing, ISO period-end date, verified `evidence_id`, and a verbatim
     `passage` (8 to 320 characters). Prefer a period-matched IstFin filing passage. For a
     disclosure without structured period metadata, include the reporting date in the excerpt.
     Only companies where every required check is `passed` with verified evidence belong in the
     qualified tier ("No companies passed" is a valid outcome). Keep companies with a documented
     `material_concern` or `unresolved` check in a separate "worth investigating" tier and
     distinguish a known concern from an unread filing.
   - **Value and return.** For each operating-company finalist, show operating cash flow less
     capital expenditure, the reporting period and basis, and any material one-offs. Explain
     whether a cheap multiple depends on peak earnings, non-operating income or stale data.
     Use an appropriate sector measure and explain it where cash flow or operating multiples
     are unsuitable. Show one comparable shareholder-return scenario across every finalist using
     the same dated starting prices, horizon, currency, FX scenario and dividend treatment:
     when using EV/EBITDA, bridge exit enterprise value to equity value by subtracting exit net
     debt; when using P/E, arrive at the same endpoint through exit EPS.
     Do not use broker target upside (İş Yatırım `upside_potential` or `hedeffiyat.com.tr`
     `analyst_targets`) as the primary ranking criterion or as an expected return; treat sell-side
     targets only as a secondary reference with analyst count, nominal TRY basis and staleness
     caveats when publication dates are unverified. Label assumptions, reported figures and broker
     targets separately. Explain the ranking tradeoffs and flag gaps where a return case cannot
     be supported. Say when no candidate meets all required criteria.
5. **Compare historical USD risk.** Use `data_market_aligned_prices` with up to 18 stocks plus
   `USDTRY=X` and `XIST:XU100` per request. Prefer 3 to 5 years of daily bars. Check actual dates,
   dropped bars and price bases. If more names need coverage, repeat FX and XU100 in each batch.
   Disclose different windows and use one shared window for any joint risk statistic. For newer
   listings, show the shorter shared window and its benchmark. Matched dates can have different
   quote times.
   - Convert each stock and index level to USD by dividing its TRY series pointwise by
     `USDTRY=X` (TRY per USD). Use `calc` with the aligned `columns` as named `values`, not
     rounded prices or manually expanded expressions. `calc` also supports pointwise `+ - * /`
     with scalars and equal-length series for buy-and-hold USD wealth paths. For a basket
     ordered LOGO, ENKAI, USDTRY, XU100, an example `calc` call is:
     ```json
     {
       "values": {"logo": "prev:e1.columns[0]", "enkai": "prev:e1.columns[1]", "fx": "prev:e1.columns[2]", "xu100": "prev:e1.columns[3]"},
       "expression": "{\"XIST:LOGO\": logo / fx, \"XIST:ENKAI\": enkai / fx, \"XIST:XU100\": xu100 / fx, \"benchmark_returns\": returns(xu100 / fx)}"
     }
     ```
     Use identifier-safe variable names such as `logo` and `enkai` and avoid function and
     constant names. Use actual evidence IDs in place of `e1` (aligned prices) and `e2` (USD calc).
   - Validate one `compute_risk_drawdown` call before batching the ranked names and XU100:
     `{"closes": "prev:e2.result.XIST:LOGO", "dates": "prev:e1.dates"}`.
     For each name and XU100, report USD price return and maximum drawdown on the same dates
     or explain the gap. Use first and last USD closes and elapsed years for point-to-point CAGR.
     Check a recent sub-window and include any computed 1- or 2-year results.
6. **Evaluate portfolio risk and weights when a portfolio is requested.**
   - Use `compute_risk_correlation` on the aligned USD holding closes and report the key
     correlations. Use `compute_portfolio_optimization` with `method="risk_parity"` or another
     justified long-only baseline. For proposed, equal-weight and risk-budgeted weights, use
     `compute_portfolio_decomposition` on the same closes with the aligned `periods_per_year`.
     Exclude FX and benchmark series from holdings. Report capital weights and component risk.
   - Pass each portfolio's return series as `returns` to `compute_portfolio_performance`, the
     calc result `prev:e2.result.benchmark_returns` as `benchmark`, and the aligned
     `periods_per_year`. For a buy-and-hold wealth path, compute `returns(wealth)` first. Pass a
     consistent `risk_free_annual` such as the `t_bill_rate` from `data_market_rates` and label it.
     Run `compute_risk_drawdown` with the portfolio's `returns` and the aligned `dates` (one more
     date than returns). Compare cumulative return, annualized return and volatility, and maximum
     drawdown. Label decomposition's `annual_return` as the arithmetic annualized mean.
   - State hindsight and survivorship bias. If alignment or USD math fails, state the gap and
     withhold quantitatively sized weights.
7. **Check dividends, FX and costs where material.**
   - **Dividends:** Do not cite `data_market_bist_screen`'s `dividend_yield` as current yield
     (it is prior reported-year yield and stale vs current price). For high-yield candidates use
     the dossier's `ttm_dividend_yield` when available or call `data_market_bist` with
     `dataset="corporate_actions"`. Check payout coverage, ex-dates, capital changes and recurring vs
     special payments. For income estimates, separate paid, approved and proposed dividends from
     estimated recurring cash and show base and downside cases at common FX assumptions.
     Mark incomplete ranges unknown. borsapy closes are split-adjusted but exclude
     cash dividends. Use USD total return only with compatible cash events, share adjustments,
     FX and benchmark; otherwise use price returns. Never add today's yield to historical returns.
   - **FX and investor costs:** Report material net FX positions and hard-currency revenue
     share from local PDFs, `data_market_bist`, or primary IstFin KAP disclosures when
     available (preferring the latest reported quarter already opened, and flagging large net
     short FX balances explicitly). If a holding's latest FX footnote is not surfaced in one
     primary lookup, state the gap instead of chasing extra per-ticker web visits. Verify tax
     with current GİB guidance for the investor's residence and account. For a Turkish resident
     individual, the usual starting points are 0% Turkish withholding on qualifying BIST
     share-sale gains and 15% withholding at cash dividend distribution; check exceptions,
     filing requirements and treaty treatment. State any assumed FX conversion spread and
     commissions separately. Don't present gross estimates as after-tax.

## Principles

- Keep ranked lists centered on valuation, governance and prospective returns. Report the USD
  risk window and XU100 comparison. Flag unavailable inputs and explain what would change the rank.
- For portfolios, explain sector weights using macro readings and verified company fundamentals.
  For explicit sizing requests, give TRY quotes, USD/TRY, USD sizes (use `calc`), weights, risk
  shares and the evidence that would change sizing.
- When sources exist, call `compose_citations` and attach numbered `[N]` markers to material claims.
