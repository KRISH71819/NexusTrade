# Phase 4 · Implementation journal

System A tag and dedicated branch verified. Its original 95 tests passed before cleanup. The tagged, superseded runtime and research sandbox were removed from the implementation branch after a byte-for-byte Git check. The historical V2 tree was absent here. Source history, database collections, and hosted systems were preserved.

The first private application run passed 13 tests covering the cold cash book, aligned input cutoff, partial fills, cash and fee accounting, concurrency, order-timeout recovery, authenticated dashboard and a disarmed live route. The production frontend compiled. A synthetic eight-packet replay selected 20 names in both isolated books. Its ₹1,125.31 of estimated fees and ₹51,216.49 ending cash are fixture expectations, not observed market results.

The follow-on work implemented manual mode selection, account-capped allocation, a dedicated Dhan price collector and execution worker, order lookup after ambiguous submissions, protected limit orders and expiry. Live reconciliation runs independently of the dashboard. Mock-broker tests covered the actual worker with ₹30,000 of broker cash and a ₹10,000 authorized limit, then disarmed it and checked for further submissions.

The paper collector archives history in content-addressed monthly blocks. Provider errors and incomplete coverage remain visible. The portfolio records fill prices, fees, partials, revisions, marks and distributions. Prices remain observable through the closing phase while new executions use the conservative continuous-session cutoff. SQLite is for local or mounted durable storage. Mongo supports a versioned outbox, isolated collections and journal recovery.

The operator interface, offline scorecard, read-only feasibility probe, replay, backup and isolated restore commands are documented in the runbook. The dashboard and API were exercised together on a synthetic portfolio. The actual Upstox, hosted Mongo, FreeModel billing and Dhan account remain unverified. No deployment or live activation occurred.

The worker evaluates risk on arriving quotes. It commits at five-second intervals or sooner for a fresh working order or a breached risk threshold. Once the close record is saved, it stops persisting idle valuations for that session. A drawdown re-arm requires a flat paper book, reconciled cash and an explicit operator action with reductions selected. The original high-water mark remains in the journal. Resuming allocations is a separate control.

The dated universe loader requires at least 500 unique instruments and ISINs. The dashboard displays Dhan cash and managed holdings when the dedicated worker has published them. A separate monitor credential grants read-only access to operational fields. The off-host GitHub workflow can send optional Telegram alerts after the operator configures it.

FreeModel reserves one daily Astra call against a durable monthly budget of 440,000 allowance tokens at a conservative 2× multiplier. The reserve covers an estimate of prompt, framing and maximum completion length. Provider-reported usage remains available for the account comparison. Groq and Gemini use their own keys. Content-addressed price blocks in the private journal replace the proposed Parquet layer for the initial pilot.
