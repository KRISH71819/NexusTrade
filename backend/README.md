---
title: NexusTrade Backend
emoji: 📈
colorFrom: gray
colorTo: green
sdk: docker
pinned: false
---

# NexusTrade

Private Indian cash-equity paper trading. The production entry point is `main:app`. The server operates one Main Paper portfolio, records private market evidence and reconciles daily valuations to NSE closes. The old comparison journals are archived. The Linux Docker image serves on port 7860.

From this directory, install `requirements.txt`, set `NEXUS_OPERATOR_TOKEN` and run `python -m uvicorn main:app --port 8000`. For an account-free smoke test run `python -m nexus_next.research.replay --demo`. All paper balances and internal order prices are integer paise. The public liveness route is `/ping`. Portfolio and control endpoints require the operator bearer token.

Use Hugging Face Secrets for the Upstox Analytics Token and research keys. Use separate private durable storage for the new namespace. The paper web process has no Dhan execution credentials. The optional Dhan worker runs on a separately registered host and follows an explicit account and cash limit confirmation. Paper session counts apply only to research.

Full release and rollback instructions are in `docs/redesign/runbook.md` in the parent project.
