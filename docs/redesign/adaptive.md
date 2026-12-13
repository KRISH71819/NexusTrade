# Main Paper, market evidence and Dhan Live

Main Paper is the single active simulated portfolio. It retains its original starting capital, cash, shares, fills and historical reviews. Portfolio shows the latest quoted value alongside the official NSE close. Daily results use finalized closes. Each correction links back to its source files and earlier observations. Activity shows the paginated signal history, estimated costs, risk, outcomes and rejection reasons. Research shows observed sessions and comparisons. Daily and weekly reports summarize activity.

## What runs by itself

Main Paper can trade the owner's chosen intraday version while historical verification runs in the background. It checks the existing holdings at the NSE open. The first buy scan is 20 minutes after a regular open, at 09:35 IST. Subsequent scans use completed five-minute candles. The worker checks protective exits between scans. A scan can leave the portfolio in cash.

The initial selection uses volume-confirmed opening breakouts and recoveries after a pullback to VWAP. It ranks opportunities by estimated net return relative to planned loss and requires a gross estimate at least twice the modeled round-trip cost. It attempts to exit new positions before the close. Overnight extensions and fitted models are separate research candidates.

### Scheduled Main Paper start

The operator can use the authenticated `GET /api/research/evaluation` to read the full build digest, then `POST /api/paper/start` with only `build` and a future `start_day` (YYYY-MM-DD in India). This stores a paper-only selection with exact code, rules, costs and starting capital. Repeating the same request is safe. Check `paper_start` on the dashboard or evaluation endpoint. The first eligible session on or after the date activates the selection. New entries require current market and holdings data, the previous official close, normal controls, acceptable risk and a qualifying signal. A changed build requires review. Paper selection leaves Dhan and all earlier records untouched.

There is no session-count requirement to start paper trading. Recording gaps exclude affected days from research. The exploratory paper comparison can restart on the next complete sequence with a saved opening portfolio. It reports the restart and still needs all 60 matched sessions and 20 changed-decision days. Gaps never reset a completed failed evaluation. A formally approved research version still requires uninterrupted evidence from its start. Holdings with reconciled quantities and cash can still receive official closing marks. Research shows the independent historical evaluation and the comparison of actual paper results separately. Neither process can switch the strategy automatically. A passed historical candidate can be selected in Research after reviewing its evidence and resolving outstanding orders and positions from the previous trial.

### Risk limits

The initial rules use 0.10% planned loss per trade, 0.50% across positions and pending buys, 0.20% across related names, 5% per issuer and 15% per sector. Sixty-session correlations above 0.70 link positions. The daily intervention is 0.75%. Risk halves after a 2% drawdown or surrendering half a verified closing profit above 1%. The emergency level uses 95% of the peak and, after a verified closing gain of 3%, protects at least half of the peak closing gain. The higher level applies and can only rise within a risk period. Execution depends on fresh quotes, tradable prices and liquidity. Gaps or market restrictions can take losses past a limit.

At activation, excess portfolio risk triggers proportional simulated reductions using available depth. If inherited holdings exceed the combined stop budget on the first session, the reduction aims to free up to one trade's share of the permitted risk. The combined cap stays unchanged. Portfolio shows indicative quantities before the open. Actual fills depend on incoming bids. The emergency control cancels buys and attempts exits. Once flat, review the holdings, orders and cash in Portfolio before rearming paper risk. A new risk period keeps the original accounting history.

## Connect your own Dhan account when ready

The session requirement for **Switch to Dhan Live** is zero. The registered worker uses the intraday breakout and pullback rules, fixed to its displayed build. Paper experiments, holdings and trial approvals have separate records. The Live route uses unleveraged NSE cash-equity CNC day limit orders. It attempts to close before the end of continuous trading. A failed exit can leave real shares in the account.

1. Use an owner-controlled trading host with a static public IP registered with Dhan. Confirm account and delivery permissions at Dhan. Keep the trading host on the same application revision as the dashboard backend.
2. On a new host install the backend requirements with `python -m pip install -r requirements.txt` from `backend`. Set `DHAN_CLIENT_ID`, `NEXUS_MONGO_URI`, `NEXUS_DATABASE` and `UPSTOX_ANALYTICS_TOKEN` privately on that host. The database must match Main Paper. The default feed uses your Upstox connection. Set `NEXUS_LIVE_QUOTES=dhan` only when using Dhan market-depth access. Keep all credentials out of Git, the frontend and messages.
3. Run `python -m nexus_next.live --check` from `backend` to check local configuration offline. Then run `python -m nexus_next.live --registered-ip --prompt-token` in an interactive terminal. Enter the current Dhan token at the hidden prompt. This flag declares an existing IP registration. Dhan handles registration. The prompt keeps the new token only in memory. Dhan access tokens have a 24-hour lifetime.
4. Leave the worker running. In **Portfolio**, choose **Switch to Dhan Live**, check the account suffix and available funds, enter a positive whole-rupee cash limit and choose **Confirm real orders**. This authorizes automatic trading during market hours until disarmed. A disconnected worker, mismatched build, stale feed or unresolved broker state can prevent execution. The dashboard requires an account update within 45 seconds to activate.
5. Use **Return to Paper** to stop new real submissions. The connected worker attempts cancellation of outstanding buys. Check order status, remaining shares and any required exits directly at Dhan, especially after a disconnect or rejection. Disarming leaves broker positions in the account. A restarted worker reads the saved mode. Review the mode before restarting or replacing a token. Reconnecting with outstanding managed shares requires the prior cap. A fresh risk period after an emergency requires a review once flat.

Dhan support covers [IP registration](https://dhan.co/support/platforms/dhanhq-api/could-you-please-disable-ip-whitelisting-for-my-account-or-provide-an-alternative-solution-that-would-allow-api-access-from-a-dynamic-ip/) and [token validity](https://dhan.co/support/platforms/dhanhq-api/what-is-the-maximum-validity-of-an-api-access-token-in-dhan-apis/).

## Private market data and replay

The hosted recorder uses a private writable volume at `/nexus-tape` by default. The local default is `.nexus/tape` under the process working directory. `NEXUS_RECORDING_DIR` overrides either path. A Parquet schema probe verifies storage. Check `GET /api/research/evaluation` with the operator bearer token. Watch `recording.verified`, `state`, `counts`, `last_saved` and `dropped`. `GET /api/research/signals?limit=25` returns a `next` cursor for the `before` parameter. Keep raw market data private.

The recorder saves compressed, checksummed Parquet parts per session. It captures observed and received times, bid and ask sizes, circuits, index updates, completed candles, dated constituents, prior price history, event context, decision times, market phases and official marks. DuckDB checks the parts. A qualifying day requires a dated full roster, complete prior inputs, fresh depth for at least 90% of eligible names in at least 95% of the entry windows, index observations, a decision clock without gaps over 60 seconds, a clean end marker and matching final prices and benchmarks. Check missing evidence before treating any day as usable.

Run the following from `backend` using a private working copy of the recordings. The hosted service evaluates completed sessions automatically. Offline experiments use a local journal. `--publish` targets the configured journal and records experiments and reserved evaluation dates. Use a single authoritative evaluation journal for a trial.

```powershell
python -m nexus_next.research.trials inspect .nexus/tape
python -m nexus_next.research.trials historical .nexus/tape --publish
python -m nexus_next.research.trials forward .nexus/tape --publish
```

A licensed archive can supplement collection. Normalize each permitted session to UTF-8 JSON Lines in receipt order. The header contains `source` set to `licensed-nse`, `provider`, `license_id`, `personal_research` set to true, `session`, an offset-aware `at` at or before the open, and optional `auction_keys`. Subsequent messages have contiguous `sequence` starting at 1, offset-aware `at`, `kind`, and `value`. Supply `key` for individual instruments. Values use the application's `Quote` and `IntradayBar` formats, a timestamp and level pair for `index`, and the recorder's `inputs`, `profile`, `context`, `calendar`, `decision`, `session_end` and `official` records. See `nexus_next/research/tape.py` for the exact validation. The importer checks entitlement metadata, sequence, quantities and coverage. It reports the price against the supplied budget. Import each session into a fresh date directory and review the report.

```powershell
python -m nexus_next.research.trials import .nexus/licensed --source sample.jsonl --license-inr 0 --budget-inr 0
```

The zero values in the example assume a free sample. Use the actual quoted amounts. Candle-only diagnostics use `python -m nexus_next.research.candles START END --cache PRIVATE_DB` with ISO dates and an existing dated snapshot cache. Run `python -m nexus_next.research.diagnostics MANIFEST --cache PRIVATE_DB` on its manifest. The optional `--study STUDY_JSON` on the historical command attaches aggregate diagnostics. Candles can measure price movement. Executable comparisons require timestamped quotes and available sizes.

## Evaluating a version

The point-in-time simulator waits at least 500 ms for a later observation, uses at most one quarter of displayed depth, rounds to the tick and models 5 to 10 basis points of impact per side. The versioned fee model includes brokerage, exchange charges, taxes and delivery charges. It tracks partial fills, expiry, liquidity gaps, failed exits and doubled modeled costs. Compare realized charges with contract notes when operating a broker account.

The short-history evaluation uses 60 development sessions, a five-session separation and 120 untouched sessions. With enough history the runner uses rolling 36-month training, six-month validation and six-month test windows with five-session separations. It logs variants and reserves the unseen dates before evaluation. A failed or interrupted holdout is consumed. The regression and two-to-five-session carry variants must improve on their respective controls. The entry day counts as the first session. Carry requires positive net value, supportive conditions, verified calendar and event inputs, gap protection and a combined 10% cap. Weekends and holiday gaps trigger an exit attempt.

The runner compares INR 10,000 and INR 1,000,000 separately against the original breakout, monthly and weekly momentum, both swing references, VWAP crossover and opening-range reference. It includes Nifty 500 TRI and an exposure-matched Motilal Oswal Nifty 500 Index Fund Direct Growth NAV comparison. The latter uses average exposure retrospectively. A decision requires the configured capital to pass the net, downside, drawdown, cost, consistency, execution and paired block-bootstrap checks. Both account sizes need complete evidence. The approval binds the code, configuration, data, model and cost assumptions. Changed versions require fresh evidence. The forward trial compares observed Main Paper results against controls seeded from the same portfolio and needs at least 60 matched sessions and 20 different-decision sessions. A complete failed test pauses new entries while protection continues.
