# Phase 5 · Verification record

The tagged System A tree passed 95 tests before cleanup. Replacement checks use new contracts, independent paper books, a fixture market stream, mock Dhan and mock research endpoints. They cover incomplete data, causal prices, delayed fills, actual cash debits, sector limits, retry and restart, dividend basis, broker timeout recovery, manual mode changes, capped broker cash, provider fallback and quoted evidence checks. The scheduler entry point, API, saved journal and dashboard each have an integration check.

The production frontend was loaded in headless Edge against a real loopback FastAPI process and a new synthetic book. Login, overview, 35 ranks, activity, research, paper stop, 390-pixel layout and sign-out passed without browser errors. System A's real database was never used.

Public feasibility check on 2 December 2026 returned HTTP 200 for the Upstox NSE instrument master. The primary Nifty constituent URL and the NSE archive mirror timed out from this environment. The implementation accepts an official date-labelled roster and keeps incomplete input visible. The authenticated sample still requires an Upstox Analytics Token. No real fills, financial performance or paid model accuracy are inferred from these checks.

The legacy MongoDB server replied to a ping. It returned server error 8000 on a subsequent read from an empty, isolated verification namespace. Local SQLite export and restart recovery passed. Access and restore from the Space require a dedicated reachable storage path. The existing database and broker were kept outside the integration tests.

On 3 December 2026 the local replacement suite passed all 31 tests. The expanded checks cover immediate stream risk decisions, authenticated re-arming, close idempotency, a separate read-only health token, durable model budgets and cost-stressed benchmark comparisons. The production Vite bundle built successfully and the synthetic replay matched both original cash and fee expectations.

The follow-up release drill passed all 35 tests against a temporary local MongoDB 8.0.38 instance. It recovered an interrupted outbox, rejected a competing revision, restored a second pending outbox and confirmed that both storage backends disarm a copied Dhan book. The Mongo worker also rejected a destination still marked as restoring.

The Linux Space image started with a local mounted `/data` volume, accepted the private API and monitoring tokens, rejected a premature Dhan activation and recovered the paper stop state after container replacement. The in-image replay matched the recorded fixture. These checks exercised the Dockerfile and storage adapters locally. Space-network access, credentials, model usage and hosted storage recovery remain open.

The updated public-universe command returned 501 official constituents on 3 December 2026. It mapped 495 using the public Upstox instrument master. The observed source was the NSE archive, with a Last-Modified timestamp of 09:00:51 IST. The run required no account credentials. The live candle, corporate-action, quote and news sample still requires the Upstox Analytics Token. [Official NSE constituent CSV](https://archives.nseindia.com/content/indices/ind_nifty500list.csv)

The expanded suite passed all 37 tests with local MongoDB. The scheduler's production worker sealed both private close audits using the synthetic market, and the actual research job gave both reviewers the whitelisted aggregates. The production dashboard displayed a labeled replay audit in headless Edge on a 390-pixel screen. Replay packets claiming an Upstox source did not increase the forward-session or review counters.
