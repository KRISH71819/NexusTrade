# Phase 2 · Ownership

The application owns one scheduled paper worker and a private operator API. Inputs and quotes flow into a deterministic portfolio policy. Persist simulated fills, cash, holdings, risk and the decision together. The dashboard reads committed state. Startup, manual refresh and duplicate jobs use the same scheduler decision path. Operations carry book and time identity. A database outage blocks new risk.

The three research providers are independent of price ranking. FreeModel produces a daily research note, Gemini classifies ambiguous permitted filings, and Groq handles the weekly blind review or a compact fallback. Research cannot mutate an allocation or enable live trading.

The session audit is an immutable projection of the paper order, fill, risk and close journal. The worker seals it independently of model availability and sends only a fixed aggregate projection to research.
