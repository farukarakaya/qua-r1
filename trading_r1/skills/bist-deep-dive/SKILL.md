---
name: bist-deep-dive
description: "Question-led single-stock deep dive for a BIST company: business mechanics and moat, verbatim primary filing footnotes, multi-year USD/real operating and capital-allocation history, dividend cash coverage, reverse-engineered valuation break-evens, and an external primary-source test of the main structural risk."
tags: [bist, turkey, equity, deep-dive, filings, valuation, dividends, forensic]
domain: equity
requires_tools:
  - data_market_bist
  - data_market_bist_corporate_actions
  - data_market_quotes
  - data_market_prices
  - data_market_aligned_prices
  - data_market_news
  - data_macro_turkey
  - compute_valuation_wacc
  - compute_valuation_dcf
  - compute_valuation_dcf_sensitivity
---

# BIST single-stock deep dive

Investigate a Turkish listed company by identifying the 2 or 3 company-specific questions that can change the investment conclusion, then answering them from primary filings, footnote tables, multi-year operating data, and external industry sources.

## Workflow

1. **Anchor facts, comparability basis, and the core questions.**
   - If `data_market_bist_deep_dive` is available (hosted wiki), call it first alongside `data_market_quotes` (`USDTRY=X` + stock) and `data_market_bist_dossier`.
   - **Cached Fast Path (`available=true` from `data_market_bist_deep_dive`):** Reuse the cached `memo` sections (`Business and Moat`, `Multi-Year History`, `Earnings Quality and Payout`, `Structural Bear Case`, `Watch Triggers`) and their pinned `sources` citations directly. **Skip Steps 2 through 6:** do NOT re-search company IR archives, re-read annual/interim PDFs already summarized in the cache, or re-run external regulator searches already covered in `Structural Bear Case`. Only:
     - Inspect `new_events_since` if it contains a material new financial report, dividend, capex, M&A, or regulatory disclosure (skip routine investor-level MKK/SPK share-ban or share-conversion notices).
     - Fetch only any missing live market inputs needed for valuation (such as `data_market_prices`, `data_market_aligned_prices`, or `data_macro_turkey` for beta/WACC) or a specific narrow user question not covered by the cache.
     - Jump straight to **Step 7** to compute live EV, break-evens, DCF/SOTP, call `compose_citations`, and write the report using numeric `[N]` citations (never `[eN]` evidence IDs).
   - **Full Cold Path (`available=false` or no wiki):** Continue through Steps 2 to 6 below. If `data_market_bist_dossier` is available, call it first; else call `data_market_bist` (`profile`, `income_statement` with `periods=10`, `balance_sheet` with `periods=10`, `cash_flow` with `periods=10`, `income_statement` with `cadence="quarterly"` and `periods=12`, `corporate_actions`, `holders`), `data_market_quotes` for the dated TRY price and `USDTRY=X`, and `data_market_prices` for `USDTRY=X` (`period="10y"`, `interval="1mo"`) in one parallel batch.
   - Record the reporting currency, unit scale, period span (standalone quarter vs cumulative 6M/9M vs FY), and accounting basis (TMS 29 inflation-adjusted, USD/EUR functional currency, or BRSA nominal for banks) before combining figures across filings. Check `period_freshness` and `filing_lag_note` so structured feed lag is reconciled against the newest KAP filing.
   - Formulate the 2 or 3 questions that decide the case before diving deeper (for example: Is reported EBIT sustainable? Is the dividend funded from cash flow? Can the main structural risk erode the core segment?).

2. **Read primary filings verbatim AND launch external + archive searches early (Full Cold Path only; skip when `available=true`).**
   - Do not wait until late rounds to search external industry sources or older annual reports. Right after Step 1, run a single parallel wave covering:
     - **Recent KAP disclosures and multi-year archives:** When KAP tools are available, call `data_market_kap_news` filtered to `types=["FR", "ODA"]` with `limit=50` (use at most two calls and report any gaps in date coverage) and call `data_market_kap_reports` for multi-year *Finansal Rapor* (`report_type="financial"`), *Faaliyet Raporu* (`report_type="activity"`), corporate governance (`"governance"`), sustainability (`"sustainability"`), dividend policy (`"dividend_policy"`), or valuation (`"valuation"`) archives. Read key disclosures and discover PDF attachments with `data_market_kap_disclosure`. Without those tools, use `data_market_news` and `data_market_bist` (`dataset="disclosure"`).
     - **Company IR archive (5 to 7 years):** Search in Turkish and English for the latest *Faaliyet Raporu*, audited IFRS/TMS statements, *Yatırımcı Sunumu*, and prior-year annual reports on the company's IR site to reconstruct multi-year operating KPIs.
     - **External primary / regulator sources:** Search in parallel for external Turkish and English industry/regulator reports relevant to the company's #1 structural risk (EPDK, GAZBIR, BDDK, TUIK, ODD, TEIAS, EPIAS, DHMI, TCMB, or global peers).
   - When `visit` opens a multi-page PDF, pass **Turkish keywords** for Turkish KAP PDFs (such as `bölümlere göre`, `nakit akış`, `hasılat`, `finansal yatırımlar`, `inşaat sözleşmeleri`, `kâr payı`, `satış hacmi`) in `visit(..., query="...")` to locate exact note pages, then call `visit(..., pages="start-end")` to read those tables verbatim and obtain clickable `#page=N` citations. Do not brute-force sequential pages when a targeted query or heading index can jump straight to the note.

3. **Map business mechanics, physical moat, and unit economics.**
   - Explain how the business actually earns money: pricing and cost pass-through (commodity pass-through vs spread vs regulated tariff vs fixed-price contract), regulatory licenses and expiry dates, physical asset footprint, customer concentration, and named contracts or capacity expansions from disclosures.
   - Reconstruct the 2 or 3 operational KPIs that drive profit across 4 to 7 years, plus quarterly seasonality where material (for example: volume and margin per unit, settlements x volume per settlement, store count x like-for-like sales, occupied GLA x rent, backlog x segment margin). Separate organic growth from acquisitions.

4. **Build a multi-year hard-currency and capital-allocation track record.**
   - Pull multi-year annual and recent quarterly statements (`data_market_bist` with `periods=8` or more and `cadence="quarterly"`, plus primary PDF tables for earlier years when needed) and translate TRY figures into USD using matching FX rates (`data_market_prices` on `USDTRY=X`) when the company reports in TRY. State any TMS 29 comparability break explicitly.
   - Compute with `calc`: multi-year revenue, EBIT, and net profit CAGRs; operating cash flow, capex, and free cash flow conversion; ROIC trend; net cash or net debt; and annual cash dividends per share in USD (distinguishing paid, declared, and advance payouts).
   - Trace the 2 or 3 largest capital-allocation decisions (plant expansions, acquisitions, debt paydowns, buybacks, special dividends, or controlling-shareholder transactions) and compare original rationale against subsequent operating returns.

5. **Run footnote earnings-quality and payout-coverage tests.**
   - Check operating cash flow versus net income and EBIT across multiple years. Inspect working-capital timing (such as billings ahead of work on construction contracts, receivables, or inventory), deferred-tax windfalls masking pretax losses, fair-value revaluations, and net FX exposure.
   - Test dividend sustainability: compare operating cash flow less capex against cash dividends paid (excluding minority distributions). When filings do not separate maintenance capex from expansion capex, compute the break-even sustaining capex or operating margin at which cash flow stops covering the payout.

6. **Test the #1 structural bear case with external primary data.**
   - Name the single strongest structural threat that could make the stock a value trap (regulatory change, infrastructure substitution, market saturation, geopolitical/sanctions lock-in, tariff cap, or cyclical peak margins).
   - Break the bear case into 1 or 2 falsifiable quantitative questions and run Turkish and English searches for **external primary sources** outside the company's own filings: Turkish regulators, ministries, and industry associations (such as EPDK, GAZBIR, BDDK, TUIK, ODD, TEIAS, EPIAS, DHMI, TCMB), global peers, or trade data.
   - Quantify TAM, penetration, replacement or churn pace, and implied runway using `calc`, stating conservative assumptions explicitly.

7. **Reverse-engineer the valuation and explain the mispricing.**
   - Rebuild enterprise value transparently with `calc` from the dated share price, non-treasury share count, FX rate, financial borrowings and leases, minority interests, cash, and financial investments. Enforce strict numerator/denominator alignment: never double-count an asset whose earnings remain in EBIT (for example, if investment property is deducted from market cap, exclude rental EBIT from the multiple's denominator; if rental EBIT stays in EBIT, leave investment property in EV). Where securities or illiquid investments are material, show the EV bridge at carrying value and under an explicit haircut (for example 10% to 20%).
   - Work backward from today's share price to the sustainable EBIT, margin, FCF yield, or capex level implied by the current multiple, and compare that implied outcome with the company's own history. Add a DCF (`compute_valuation_wacc`, `compute_valuation_dcf`, `compute_valuation_dcf_sensitivity`) only as a secondary cross-check grounded in those explicit assumptions, never as a black-box verdict.
   - Call `compose_citations` before drafting and cite only verified `[N]` numbers from that list (never convert internal `[eN]` evidence IDs into `[N]` citations). State why the mispricing may exist (market dislocation, flow/liquidity, macro stigma, governance discount, or genuine business risk) and close with the specific next filing date and exact numeric observations that would confirm or break the thesis.

## Principles

- **Question-led, not template-led:** Spend most of the tool budget on the 2 or 3 questions that move the valuation, not on generic boilerplate or third-party analyst price targets.
- **Verbatim tables over lossy summaries:** On a Cold Path build (or when checking a new post-cache filing), always inspect material footnote tables with `visit(..., pages=...)` before citing numbers from multi-page PDFs. On a Cached Fast Path hit (`available=true`), trust the cached verbatim facts and pinned sources unless a newer filing supersedes them.
- **Break-evens beat false precision:** Showing the exact margin, volume, or sustaining capex level where valuation or dividend coverage fails is more informative than an undocumented point estimate.
- **Outside view is mandatory:** Company disclosures explain what happened; external regulator, industry, or peer data tests whether it can continue.
- **Exact arithmetic and grounding:** Run every derived multiple, CAGR, bridge, and break-even through `calc`, cite every figure with its `[N]` source and period, and state data gaps plainly.
