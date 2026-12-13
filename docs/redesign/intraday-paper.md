# Original intraday breakout reference

This is the archived comparison strategy. Use the [adaptive strategy guide](adaptive.md) for the current worker and trial procedure.

Main Paper keeps its cash, holdings, and journal. The production worker retires calendar-based allocations and archives the alternate ledgers outside the session. Old positions are marked inherited and use protection against a decline from their cutover mark or two finalized closes below the 50-day average. Daily and weekly research reads the Main Paper journal. While the historical replay and approval are pending, Activity records observed signals with prospective entry details and creates zero entry orders. The first approved intraday trial starts on an NSE session after the approval date.

## Signals and execution

- The worker scans the top 35 strength and fundamentals candidates and the top 20 by interval-relative volume, alongside current holdings. It starts after the first 15-minute exchange range and looks for closes above that range and session VWAP with at least 1.5 times the preceding 20-session median volume for that interval. VWAP uses the typical price of each completed minute, weighted by its volume. A scan needs volume and completed-bar coverage on 90% of the eligible universe. Quotes carry their provider timestamps and later observations drive fills. Late scans and missed orders appear in the paper journal.
- Sizing uses the stock's median opening-range width, recent versus longer-run index volatility, breadth, drawdown, estimated fees, and the existing allocation limits. Inherited positions occupy capital and slots until their own exits. Signal orders expire within five minutes. The stop, initial target, and trailing protection persist through restarts. The late-session exit can use available quotes up to the exchange close. A blocked exit stays due into the next session.
- A carry is limited to the next calendar day when it is an NSE session. The worker requires a current event calendar and no scheduled results or verified adverse disclosure. It also requires a profitable position after fees, a bid above VWAP, and an index mark above the prior close. A calendar or quote outage defaults to attempting the closing exit.
- The simulator reserves delivery fees on new buys and reclassifies shares closed on the entry day to the intraday tariff. It maintains the delivery cost for carried shares. Fills remain estimates based on executable top-of-book depth and modeled price impact.

## Replay input

From `backend`, run `python -m nexus_next.research.breakout_replay PATH.jsonl`. Keep the data private. Supply one JSON object per consecutive NSE session, ordered by date.

| Session field | Expected evidence |
| --- | --- |
| `session`, `snapshot` | Serialized `Session` and `Snapshot` records with the dated eligible membership and prior finalized closes. |
| `actions`, `prices`, `context` | The action map, swing price features including the 60 index returns, and filings/fundamentals with publication and observation timestamps. These match the stored snapshot and swing inputs. |
| `profiles` | Instrument key to `{"range": medianOpeningWidthFraction, "volume": {"15": medianVolume}}`. The volume keys are minutes from the session open and the samples must precede this session. |
| `tri_prior`, `tri` | Official Nifty 500 Total Return Index levels for the previous and current close. |
| `packets` | Chronological objects with an aware `at`, optional `minutes` mapping instrument keys to completed `IntradayBar` records, `quotes` mapping instrument keys to `Quote` records, and `index` mapping the index key to `[quoteTimestamp, level]`. Include `calendar` observations when known. For carry pass `tomorrow`, `earnings_known`, and affected instrument keys under `earnings`. Quote packets must preserve the observed event order and depth. |

Historical replay reports monthly, weekly, swing, technical and VWAP comparisons for ₹10,000 and ₹10 lakh. Only observed matched sessions contribute. The historical gate uses at least 120 sessions and the ₹10 lakh monthly baseline. Review the other comparisons and the small-account result before approval. `--publish historical` writes the result to the database selected by the backend environment. A passing result exposes the approval form in Research.

After the trial begins, `--publish forward` evaluates actual Main Paper closes against a monthly reference replay seeded from the same ledger. Use data starting on the first approved trial session. The evaluation checks at least 60 matched sessions and 20 sessions with different decisions, return in each half, doubled modeled costs, drawdown, downside performance, and Nifty 500 TRI. A failed complete evaluation pauses new entries while exits continue. Offline replay uses temporary ledgers in memory.

## Release checks

Run the backend tests and build the frontend. Release outside NSE market hours. Verify the hosted dashboard lists one active book and that archived ledger balances are readable. Verify the feed's completed bars, current calendar, and close reconciliation during the first monitored session. Historical tick-level evidence and hosted forward results are required for strategy evaluation.
