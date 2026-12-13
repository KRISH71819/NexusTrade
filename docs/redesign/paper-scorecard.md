# Original paper scorecard

The [adaptive strategy guide](adaptive.md) supersedes this archived experiment.

Hosted sessions observed in this implementation run: **0**. Live activation remains disarmed. The eight-packet synthetic replay exercised two isolated ₹10 lakh books and selected 20 names each, with 20 simulated fills per book. Each ended with ₹51,216.49 cash, ₹1,125.31 fees and ₹9,98,027.71 equity. Synthetic sessions do not advance the real-session counter.

The scorecard command `python -m nexus_next.research.scorecard REFERENCE.csv` aligns dated observations against an operator-supplied TRI, investable proxy and optional System A series. It reports incomplete sessions, missing reference dates, net growth, drawdown and block-bootstrap intervals. It also compares with a passive portfolio held at the prior observation's equity exposure and supports infrastructure charges and a trading-cost multiplier. It assumes the remaining passive cash earns zero. Review actual exposure, turnover and unfilled orders across at least 60 observed sessions and three reviews. The comparisons based on longer-history point-in-time data, prospective research model quality, broker statements and independent operator signoff remain open.
