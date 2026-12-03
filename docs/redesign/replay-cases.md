# Phase 3 · Replay cases

Start with cash and enough synthetic names for a nontrivial cross-section. Call the scheduler before market open, inside the rebalance window, on subsequent fresh quotes and again after expiry. Repeat identical inputs after reopening the store. Independently check cash debits, holdings, realized fees, order uniqueness, partial fills, limits and account identity. Deliberately withhold a required bar, then retry during the window. Feed stale quotes and a holiday. Never backfill a missed fill.

A small arithmetic case uses a ₹5,000 target, ₹510 protected price and four existing shares. The maximum incremental order is five shares before tighter limits. One full 9-share purchase at ₹510 costs ₹4,590 plus fees.
