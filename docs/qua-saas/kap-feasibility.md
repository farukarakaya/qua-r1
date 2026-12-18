# KAP feasibility audit, 2026-12-18

**Decision.** Use [bounded public queries](bist-snapshots.md) on demand for
hosted and local research. Keep scheduled bulk collection off. IstFin is
available for manual comparisons only. Live checks for GARAN 1712776 returned
CA and confirmed an update. The 2026-12-10 NTGAZ close returned P/B of 0.8848
using the dated İş Yatırım market value and filing 1691844. P/E stayed null.

## Market and historical checks, 2026-12-18

The Turkish [search form](https://www.kap.org.tr/tr/bildirim-sorgu) posts
to `/tr/api/disclosure/members/byCriteria`. Use inclusive Istanbul dates and
leave member type and other filters empty for the market comparison. Restricting
member type to IGS missed 21 IstFin IDs on December 16. This sample covers the
member search only. Separate fund coverage and server limits remain untested.

| Istanbul date | KAP | IstFin | KAP only | IstFin only |
| --- | ---: | ---: | ---: | ---: |
| 2025-06-16 | 206 | Plan limit | | |
| 2026-06-16 | 293 | Plan limit | | |
| 2026-08-03 | 369 | Plan limit | | |
| 2026-10-01 | 330 | 330 | 0 | 0 |
| 2026-11-03 | 344 | 344 | 0 | 0 |
| 2026-12-12 | 0 | 0 | 0 | 0 |
| 2026-12-16 | 477 | 476 | 1 | 0 |
| 2026-12-17 | 457 | 457 | 0 | 0 |

All 1,607 shared IDs matched on publication instant, symbol set and
`disclosureType` across 19 IstFin pages. KAP returned [1712525](https://www.kap.org.tr/tr/Bildirim/1712525)
for DGNMO and OSTIM. Its detail loaded on KAP and returned HTTP 404 on IstFin.
Keep the filing. Eleven KAP titles read Finansal Rapor where IstFin specified
a bank (9), insurer (1) or financial institution (1). Preserve KAP titles.

All 27 IstFin corrections had DUZENLENEN. The one DUZELTILEN filing was
the superseded record. All 293 IstFin updates lacked a positive list marker.
Detail checks on 1712776, 1712944 and 1691918 agreed with IstFin for an update,
a correction and a superseded record respectively. These spot checks do not
verify all 293 updates. Missing answers stay unknown.

Single-day KAP records matched the corresponding slices of two-day searches
for the three plan-limited days and December 16 and 17. Across four consecutive
windows from 2025-12-17 through 2026-12-17, the six issuers below returned the
same 848 unique IDs, titles, times, classes and symbol sets as their company
pages. Native types matched all 74 earlier IstFin references, resolving the 46
raw class differences below. These comparisons cannot rule out shared omissions
or establish full archive coverage.

Replaying all eight dates twice into fresh PostgreSQL produced 2,476 source
revisions and 2,476 events. Paging by date and by native type reproduced
exact IDs, timestamps and symbols for CA (615), DG (391), DUY (747), FR (111)
and ODA (612). No provider responses or credentials are stored in the repo.

## Public pages sampled

The [BIST company directory](https://www.kap.org.tr/tr/bist-sirketler) maps each
stock code to an mkkMemberOid. Split comma-separated codes such as GARAN and TGB.
Use that ID in /tr/bildirim-sorgu-sonuc?member=... . Using kapMemberOid instead
returned HTTP 200 with empty results for five companies.

| Company | Rows | Earliest filing | Latest filing |
| --- | ---: | --- | --- |
| ASELS | 127 | 2025-12-19 | 2026-12-10 |
| EREGL | 111 | 2025-12-30 | 2026-12-03 |
| GARAN | 357 | 2025-12-17 | 2026-12-17 |
| KCHOL | 130 | 2025-12-17 | 2026-12-10 |
| NTGAZ | 69 | 2025-12-22 | 2026-11-13 |
| THYAO | 113 | 2025-12-29 | 2026-12-16 |

The six pages contained 907 rows and 848 distinct IDs. Each count matched its
displayed total. Replaying the saved responses through the pinned borsapy
get_disclosures with limit=1000 produced the same counts. The default limit is
20. Raising it only exposes rows already in the response. The observed span
does not establish a guaranteed retention period.

| Capability | Finding |
| --- | --- |
| Metadata | Next.js disclosureBasic records carry ID, Istanbul publication time, title, summary, class, stock codes, related stocks and attachment count. All 907 rows included the requested symbol after resolving long text references in filings 1700080 and 1671000. |
| Classification | Observed FR, ODA, DG and DKB. DKB has no direct match in our IstFin request enum. Preserve raw values. The 19 DUZENLENEN rows do not establish separate correction and update flags. |
| Details | Existing parser extracted text and one attachment name each for [1691844](https://www.kap.org.tr/tr/Bildirim/1691844) and [1691846](https://www.kap.org.tr/tr/Bildirim/1691846). Download links were present. A HEAD request for the first PDF returned HTTP 200 and application/pdf. Structured block equivalence remains unverified. |
| Citation check | Both December 10 NTGAZ reports matched all eight distinct cited IDs on the NTGAZ page. All six titles in the second report matched. |

## IstFin parity references, 2026-12-17 21:00 UTC

Four bounded read-only IstFin requests completed after the daily quota reset. The
saved references cover the six companies for 2026-12-01 to 2026-12-16 and
2026-11-02 to 2026-11-06, disclosure 1691844, and NTGAZ ratios for 2026-12-10.
The saved KAP company pages predate the IstFin capture. Both windows had ended
before either capture.

### Disclosure lists

IstFin returned 44 items for the recent window and 30 for the older window, with
no further pages and no narrowed coverage. All 74 items appeared on the six saved
KAP company pages, and the pages held no extra rows in either window. Publication
instants, titles and symbol sets matched for all 74 items after removing the XIST
prefix from IstFin symbols.

Raw disclosure class differed on 46 items:

| KAP class | IstFin type | Items |
| --- | --- | ---: |
| ODA | CA | 19 |
| DKB | DUY | 17 |
| DKB | CA | 8 |
| DKB | ODA | 2 |

KAP DKB is absent from IstFin's request type list and IstFin splits those filings
across three types. For company HTML alone the snapshot adapter
keeps the raw class in raw payloads. It maps FR to an earnings event, ODA and DKB
titles for buybacks, dividends, capital changes, conversions, non-equity
instrument transactions and debt redemptions to a corporate action event and the
CA cache invalidation class, and other classes to a filing event. On the 907 saved
rows this yields 228 corporate action disclosures (177 ODA, 51 DKB), 87 earnings
and 533 filings. It matches 22 of 27 IstFin CA reference items; the other 5 are
SPK trading ban notices classified as filings here. The material title filter
applies to both ODA and DKB and marks 184 rows.

### Update and correction flags

IstFin marked 14 GARAN buybacks as updates. None had an isChanged marker on
the KAP company list. On 2026-12-18 we checked the original detail pages.

| Filing | List marker | Update answer | Correction answer |
| --- | --- | --- | --- |
| [GARAN 1712776](https://www.kap.org.tr/tr/Bildirim/1712776) | Empty | Yes | No |
| [ASELS 1607068](https://www.kap.org.tr/tr/Bildirim/1607068) | DUZENLENEN | No | Yes |
| [GARAN 1712944](https://www.kap.org.tr/tr/Bildirim/1712944) | DUZENLENEN | No | Yes |

All three related IDs were null. The adapter reads the explicit Turkish
answers from the detail first. It uses DUZENLENEN as a correction signal
when the detail has no answer. It preserves related IDs separately.
The snapshot tools return null for an unknown flag. The wiki's boolean
columns record positive evidence only. The list alone cannot verify the
14 updates, and the two correction samples fall outside the reference windows.

### Disclosure detail 1691844

Metadata matched for id, title (Finansal Rapor), type FR, publication instant
(2026-11-03T18:20:43+03:00) and symbol NTGAZ. Both sides reported one attachment
with the same name (Naturelgaz SPK -30.09.2026.pdf) and download URL. Both flag
fields and related IDs were empty.

Body structure differs. IstFin returned 34 section blocks and 161 field blocks
with Turkish display labels. The borsapy parser returned 165 current-period fact
blocks keyed by taxonomy labels, 45 row blocks and 5 text blocks. Fact values
in cells whose label class carries negatedLabel, negatedTerseLabel or another
negated label style are negated to the XBRL sign. After that, 159 of the 161
IstFin field values equal a KAP fact value. The remaining 2 EPS values differ in
column: IstFin reports -0.13000000 from the quarter column, while the parser
stores cumulative basic EPS 0.92000000 with prior comparative 1.00000000. Body
equivalence is therefore not established for display text, and the EPS column
mapping differs.

### Historical ratios, NTGAZ across filing windows

IstFin references were captured for four windows around the 2026 NTGAZ filings:
2026-02-25 to 2026-03-06 (8 days, as_of 2025-12), 2026-05-04 to 2026-05-15 (10
days, as_of 2026-03), 2026-08-03 to 2026-08-14 (10 days, as_of 2026-06), and
2026-11-03 to 2026-11-13 (9 days, as_of 2026-09). Together with 2026-12-10 they
cover 38 trading days. IstFin switched as_of_quarter on each publication date
itself: 2026-02-25 20:50, 2026-05-04 18:20, 2026-08-03 19:32 and 2026-11-03
18:20 Istanbul time. Comparing day closes to these rows requires an end-of-day
cutoff; our calculator applies the exact publication instant.

Our comparison snapshot used raw closes from borsapy with adjust disabled,
690,000,000 shares from issued capital of 690,000,000 TRY at 1 TRY nominal, and
the four saved filings with their comparative columns. The same basis label was
given to every filing, which the statements do not support. Every 2026 interim
filing restates 31.12.2025 attributable equity to its own presentation basis:
5,041,924,649 in the 2025-12 filing, 5,548,142,375 in the 2026-03 filing
(factor 1.100402), 5,937,293,386 in the 2026-06 filing (1.177585), and
6,267,980,393 in the 2026-09 filing (1.243172). Against that snapshot IstFin
differed as follows:

| Window | pe | evSales | evEbitda | pb |
| --- | ---: | ---: | ---: | ---: |
| as_of 2025-12 | +10.04% | +10.03% | +10.03% | +10.04% |
| as_of 2026-03 | +9.05% | +9.82% | +9.08% | 0.00% |
| as_of 2026-06 | +21.45% | +23.15% | +21.33% | 0.00% |
| as_of 2026-09 | +25.87% | +23.20% | +21.60% | 0.00% |

The 2026-12-10 row shows the same pattern as 2026-09: our mixed-basis snapshot
gave pe 6.5279, pb 0.8848, evSales 0.6299 and evEbitda 2.7327, while IstFin
reported pe 5.1864, pb 0.8848, evSales 0.5113, evEbitda 2.2472 and peg 0.7384.

IstFin's values are reproduced to four-decimal rounding across all 37 window
days by using a restated FY2025 baseline plus the current and prior-year YTD
comparatives:

- trailing earnings, sales and EBITDA equal factor times the FY2025 filing
  amount plus current YTD minus prior-year YTD;
- enterprise value equals market capitalization plus the current filing's net
  debt, and book value equals the current filing's attributable equity;
- the factor is 1.100402 for the 2025-12 and 2026-03 windows, and 1.243172 for
  the 2026-06 and 2026-09 windows.

Maximum relative error over the 37 days was 0.001% for pe, 0.005% for pb,
0.009% for evSales and 0.002% for evEbitda. PEG is now present in every
IstFin window (0.0741 to 0.0867, 0.2803 to 0.3173, 0.1783 to 0.1982, and
0.7504 to 0.8693). In the 2025-12 window PEG matches pe divided by 107.09%
(maximum error 0.036%), the growth of restated FY2025 earnings (991.0 mn) over
the FY2024 comparative earnings (478.5 mn). PEG growth in the other windows is
27.7%, 31.8% and 7.0%; those require prior-year interim statements older than
the company page and were not independently reproduced.

Two point-in-time problems follow from the factors. The 2025-12 window dates
(2026-02-25 to 2026-03-06) use the 1.100402 restatement that first appears in
the 2026-03 filing published 2026-05-04. The 2026-06 window dates (2026-08-03
to 2026-08-14) use the 1.243172 restatement from the 2026-09 filing published
2026-11-03 instead of the 1.177585 restatement available on 2026-08-03. IstFin
appears to apply later restatements retroactively in these samples. The
reference history cannot establish point-in-time correctness.

**Ratio policy.** Use only statements published by the close. Require matching
monetary basis, scope and sector for trailing inputs. No automatic rebasing.
The mixed-basis values above are a diagnostic experiment. Replaying December 10
with a distinct basis per statement vintage and its corresponding comparative
gives P/B 0.8848. P/E, EV/sales, EV/EBITDA and PEG are null. Prior-year trailing
EPS also lacks the September 2024 comparative. Missing values must remain visible
in comparisons.

## Repeat the audit offline

Save the original Turkish company results or disclosure HTML before browser
rendering. Run from the project root. Options depend on the comparison.

```sh
uv run --locked python -m scripts.audit_kap company.html --report report.md --istfin news.json
uv run --locked python -m scripts.audit_kap 1691844.html --detail-id 1691844 --istfin-detail detail.json
```

Use serialized NewsOutput from a first-page, single-company IstFin query with
explicit inclusive dates and no keyword or type filters. The list comparison
reports missing and extra IDs, field differences (publication instant, title,
type, symbols) and update or correction flag differences between KAP change
values and IstFin flags. The detail comparison reports metadata differences,
declared and parsed attachment counts, attachment name or URL differences and
both flag sets. A pending cursor suppresses KAP-only claims. For complete
comparisons collect all reference pages for the same window first. Check
narrowed coverage and investigate differences before drawing conclusions. The
script makes no network requests. Tests use synthetic page fragments.

## Production gate

At the wiki's 15-minute fresh interval, refreshing N stale companies every
interval would require 4N company list requests per hour plus directory and
detail reads. Six companies would require 24 list requests per hour. Current
IstFin refreshes use one to three list pages per company before retries, plus
up to five material detail reads per body refresh. A single market-wide page
per interval would cost four list reads per hour, assuming no pagination.

[KAP's integration guide](https://www.kap.org.tr/tr/api/about/content-file/8a019492945fbe080194b26d8bed4873)
directs high-volume use to the subscriber API and describes a distribution
agreement, IP authorization and an API key. Evaluate its disclosure list,
last index, blocked disclosures, details and attachments for hosted ingestion.
Confirm historical coverage, permitted storage and redistribution, quota and
hosted access before scheduling collection. No load testing was performed.

Before scheduling bulk collection, verify archive coverage independently, validate update flags
and detail bodies at scale, and resolve the EPS extraction gaps. Use native types
for market ingestion. Company HTML alone still requires inference. Historical
ratios require comparable statement bases because IstFin revises history.
Prior-period comparative extraction is available through `--comparative`.
