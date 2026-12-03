# Phase 1 · Market inputs

Resolve members by NSE cash segment and ISIN with a dated Nifty 500 constituent file. Require at least 500 unique ISINs so a truncated roster cannot lower the coverage denominator. Preserve original source, sector and time observed. Historical sessions require contemporaneous membership. Require 253 aligned closes, positive volatility, positive traded value, a previous-session benchmark, 95% universe coverage and coverage of every holding. Verify adjustment basis and corporate actions before using the prices. A partial feed produces an incomplete decision and a retry inside the permitted window.

Execution uses dated bid, ask, available size, price bands and age. Persist a private decision journal. Upstox raw feeds and restricted news never enter external model requests or public endpoints. Only cleared filing excerpts and anonymized research summaries may leave the worker. Preserve publication and first-seen time. Account and trade data stay private.

The credentialed pilot must record source and observation timestamps, tested identifier mapping, actual quotas and missing history. Fixtures exercise schemas and accounting and provide no market performance evidence.
