# Swing paper strategy

The monthly book starts as the main paper strategy. The swing strategy and technical comparison run in virtual portfolios seeded from the same sealed paper state. The original System A is bookmarked at `system-a-known-good-2026-12-02`.

## Phase 1 · Point-in-time inputs

- Finalized histories supply momentum, 50-day trends, sector-relative 63-session returns, breadth and volume confirmation. The swing ranking combines momentum, sector strength and fundamentals at 50/25/25. Official NSE Integrated Filing financials must identify the same issuer and comparable INR quarters. Trailing revenue requires four consecutive quarters. The worker refreshes financial results in rotating batches of 24 companies every 30 minutes. Names with missing evidence receive the neutral fundamental percentile.
- Pre-open and 15-minute polls check NSE, RBI, SEBI, Federal Reserve and PIB feeds. Upstox provides additional headlines. Exact issuer statements can establish a narrow set of events directly. Gemini handles less explicit filings and must return a verifiable event type, scope and quotation. The worker processes up to six candidates per poll and prioritizes newly flagged default, suspension and correction notices. Corrections require an identifiable prior filing. First-seen and verification times determine when the information can affect a trade.
- The market filter uses the prior Nifty 500 trend and breadth or the combined US-close and India VIX rule. It requires the latest preceding US weekday close and the prior NSE session’s India VIX. On a US holiday or delayed release the global condition is inactive. Brent, USD/INR and official policy releases provide context.

## Phase 2 · Paper execution and decision evidence

- The normal entry and ordinary exit review is 09:30–10:00 IST. The five-session hold rule starts with the first fill. Previously recorded positions without an opening session are treated as established. The swing books use the shared cost, liquidity, quote freshness and portfolio controls.
- Finalized price preparation can start an hour before the exchange opens. An established paper swing strategy can retry a due allocation during the same exchange session until 30 minutes before close. Recovery uses the confirmed exchange timetable, verified inputs available at the time, and fresh quotes. Recovery orders expire within 30 minutes and at least 15 minutes before close. One completed review per session is recorded, with recovered reviews marked in the journal. The closing audit preserves the reason when an allocation still misses the cutoff.
- Verified guidance cuts freeze new buys for two sessions. Binding awards require 5% of trailing revenue. A verified award or guidance raise adds ten points within its five-session window once the first finalized post-event close is up and volume reaches 1.5 times the trailing median. A verified default or ordered suspension blocks new buys for five sessions and can reduce a position once per issuer and event type. The remaining half is rounded up to whole shares. The ledger preserves the target across partial fills and restarts. A correction or expiry cancels an open disclosure order.
- The Research tab shows progress, returns, costs, exposure, disclosure coverage and strategy history. Rankings link to the chart and record the scoring inputs, filing excerpt, reason, intended quantity and simulated fills. Intraday reductions appear separately in the journal.

## Phase 3 · Research and automatic paper promotion

- FreeModel Astra reviews the sealed day with Groq fallback. Groq receives the full exchange week, missing expected sessions and prior daily proposal IDs. The registry accepts `guidance-pause-3` and `confirmation-volume-2` as measurable experiments. One version runs at a time with frozen rules.
- The Research tab shows saved provider attempts and the next retry time when a model report is pending. Reports retry after 15 minutes. The off-hours job checks the last 10 recorded paper closes for unpublished daily and scheduled weekly reports, including on holidays and after restarts. These retrospective reports use the recorded evidence for their dates. Weekly proposals from retrospective reports are saved for inspection. The separate heartbeat monitor flags overdue swing reviews and current-session reports when configured.
- Promotion requires 60 matched forward sessions, 20 sessions with changed decisions, net outperformance in both halves, outperformance at double modeled fees and slippage, no worse drawdown, and matched TRI and reconciliation evidence. The first swing version also has to beat the technical comparison. An unsuccessful trial can close after 120 matched sessions when the event, benchmark and reconciliation evidence is present.
- A qualifying version starts at the next eligible review on the existing main paper ledger. The previous strategy runs from a copy of the same positions and cash. A verified reconciliation failure or two-percentage-point deficit queues rollback. Dhan activation remains an operator action.

## Verification and handoff

- On 7 December 2026, the dashboard login was updated to load the paper journal and saved reports in batches. Background disclosure and financial reads yield while waiting for storage. Dashboard reads can retry a transient network failure without waiting behind market chart requests.
- The equity chart uses the book’s opening value, recorded marks and journal closes. It labels marks that include earlier quotes and distinguishes a pending or incomplete session from an observed paper close. A shadow book’s chart starts from its own strategy seed.
- On 9 December 2026, Market added the current Upstox daily candle as a provisional point when historical candles lagged. Rankings opens the current session snapshot and keeps earlier allocation evidence in the selector. Paper reviews use a consistent quote batch and timestamp, and missed reviews keep their last stale-quote blockers.

Run `python -m pytest -q` after installing `backend/requirements.txt`, then `npm run build` in `frontend`. Synthetic coverage includes event chronology, buy blocking, stale inputs, duplicate and partial intraday reductions, promotion, rollback, XBRL validation and the TRI parser.

After a complete hosted session, check the private Research tab for both swing books, sourced benchmark data, financial and disclosure coverage, and reconciled paper closes. Check the first full weekly review for the expected sessions and the registry’s treatment of its proposal.
