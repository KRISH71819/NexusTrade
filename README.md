# NexusTrade

Private Indian equity paper trading with an optional, separately operated Dhan live route. Main Paper evaluates the eligible Nifty 500 universe every five minutes and manages protective exits between scans. Research compares strategies in isolated simulations.

See [Main Paper, evidence and Dhan Live](docs/redesign/adaptive.md) for the current controls and [the runbook](docs/redesign/runbook.md) for setup, testing and deployment. The [design record](docs/BACKEND_REDESIGN_PLAN.md) contains the operator's provider and scheduling choices.

The System A rollback tag is `system-a-known-good-2026-12-02`. Simulated results are development evidence. Forward results are recorded only while the private paper worker runs with actual market data.
