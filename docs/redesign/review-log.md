# Phase 5 · Verification record

The tagged System A tree passed 95 tests before cleanup. Replacement checks use new contracts, independent paper books, a fixture market stream, mock Dhan and mock research endpoints. They cover incomplete data, causal prices, delayed fills, actual cash debits, sector limits, retry and restart, dividend basis, broker timeout recovery, manual mode changes, capped broker cash, provider fallback and quoted evidence checks. The scheduler entry point, API, saved journal and dashboard each have an integration check.

The production frontend was loaded in headless Edge against a real loopback FastAPI process and a new synthetic book. Login, overview, 35 ranks, activity, research, paper stop, 390-pixel layout and sign-out passed without browser errors. System A's real database was never used.

Public feasibility check on 2 December 2026 returned HTTP 200 for the Upstox NSE instrument master. The primary Nifty constituent URL and the NSE archive mirror timed out from this environment. The implementation accepts an official date-labelled roster and keeps incomplete input visible. The authenticated sample still requires an Upstox Analytics Token. No real fills, financial performance or paid model accuracy are inferred from these checks.

The legacy MongoDB server replied to a ping. It returned server error 8000 on a subsequent read from an empty, isolated verification namespace. Local SQLite export and restart recovery passed. Access and restore from the Space require a dedicated reachable storage path. The existing database and broker were kept outside the integration tests.

On 3 December 2026 the local replacement suite passed all 31 tests. The expanded checks cover immediate stream risk decisions, authenticated re-arming, close idempotency, a separate read-only health token, durable model budgets and cost-stressed benchmark comparisons. The production Vite bundle built successfully and the synthetic replay matched both original cash and fee expectations.
