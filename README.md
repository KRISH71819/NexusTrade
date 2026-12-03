# NexusTrade

Private Indian equity paper trading with an optional, separately operated Dhan live route. The baseline ranks stocks using price history and enforces portfolio limits in Python. Research uses FreeModel, Gemini and Groq through separate accounts.

Start with [implementation status](docs/redesign/RESUME.md) for the current checkpoint and [the runbook](docs/redesign/runbook.md) for setup, replay, testing and deployment. The [design record](docs/BACKEND_REDESIGN_PLAN.md) contains the operator's provider and scheduling choices.

The System A rollback tag is `system-a-known-good-2026-12-02`. Simulated results are development evidence. Forward results are recorded only while the private paper worker runs with actual market data.
