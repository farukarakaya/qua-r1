# Portfolio review improvement plan

Goal: a review that respects the investor's sell rule, compares funded alternatives, and survives a lost model stream. Implement as focused changes. Use synthetic fixtures, not an investor's session, in the repository.

## 1. Recover an interrupted model request

In `runtime/recovery.py`, recognize the observed incomplete Responses stream as transient without retrying every `APIError`. Use the existing retry budget in `runtime/model_call.py`. Retry the model request from the last completed tool round; never dispatch partially streamed tool arguments. Test the classifier in `tests/` and inject a failure between a successful tool round and synthesis. Require one tool execution, one delivered answer, no user prompt, and bounded failure on a persistent disconnect. Do not turn explicit cancellation or authentication failure into a retry.

## 2. Gate sales, then compare choices

Update the `portfolio-review` and `bist-portfolio` skills. Ask whether the change in dividend preference authorizes sales of intact businesses only if it changes the recommendation. Without that permission, distinguish a thesis break (cite the original thesis and contrary filing) from a mandate change or review-only concern. A missing thesis, NAV or payout source is a question, not evidence for a zero weight.

Compare hold, a funded first stage and the full target at the same quote and FX date. If no sales are authorized, model the first stage using available cash or future dividends when received. Do not invent contributions, spend future income today, or count contributed capital as investment performance. Show external cash, buys, sells, closing cash, one-way turnover (state convention), fees and spreads separately. Treat the full target as conditional where authorization is missing.

Separate historical paid cash, approved future entitlements and proposals from estimated recurring income. For material payers, cite a cash-flow or regulatory-capital basis and give base/downside assumptions or mark the range unknown. Compare gross and illustrative after-withholding USD cash under the same FX assumptions, including stressed payouts. Use a USD total-return test only if cash events, share adjustments, FX and benchmark are compatible; otherwise retain the price-only label. Release check: hand-verify cash conservation after costs, no forced sale under the original mandate, and partial-data disclosure using a mixed holding-company and operating-company fixture.

## 3. Reduce context with a decision checkpoint

After committing each tool round, persist a compact, session-local record referencing its source artifacts: mandate, holdings and dates, verified payout statuses, evidence and citation IDs, eligible actions, unresolved questions and next calculation. The model reads that record and recent relevant messages; detail remains accessible by ID/path. Preserve pending calls and provider-required tool message pairs. Keep sync and shared memory unchanged. Prefer a compact evidence index and targeted reads to repeated full record reads. A reconnect in the same run should not require a new round of evidence discovery. Test reload in a temporary session directory and ensure stale quotes, unresolved items and source links survive; discard partial generations and do not replay committed calls.

Measure context change with the same recorded tool responses, recording prompt tokens (or serialized input bytes for offline comparisons), evidence lookups, tool execution counts, and missing facts/citations. Proposed replay target: cut final request input size by at least half with unchanged portfolio arithmetic and traceable material claims. Track evidence retrieval separately from fresh research. Do not use total billed cost as a proxy unless cache and price data are known.

## 4. Fix provider and calculator friction

- Calculator: document a qualified quote key as a whole named value in the model-visible tool description. Reproduce both failing inline shapes, then either support them unambiguously or return an actionable named-input example. Verify the named path, ordinary dict expressions and slices; do not require manually copied quotes.
- Corporate actions: capture sanitized failing row shapes before changing the parser. Event codes 02 and 04 already have handlers. Validate units and date/status against primary disclosures; unresolved amounts are unknown, never zero. Keep provider errors explicit.
- IstFin: distinguish plan-limit errors from auth and quota failures. For a plan limit, issue a bounded narrower request when useful, retain filters, and report actual coverage or the remaining error. Test the request sequence with a mocked transport; no silent fallback.

Delivery order: land the stream fix and mandate gate independently, then the checkpoint and context replay. Calculator documentation and provider fixtures can proceed independently. Run offline tests and lint per change. Release only when a forced disconnect completes without rework and a reduced payout alone cannot cause a sale under a hold-unless-broken mandate.
