# Implementation handoff

Start here. The target is a private cash-equity paper pilot on Hugging Face. The operator requested implementation on 2 December 2026. The design record is [the redesign plan](../BACKEND_REDESIGN_PLAN.md).

| Phase | Record | Status |
| --- | --- | --- |
| 1. Specification and data | [Specification](spec.md), [data contract](data-contract.md), [experiments](experiment-registry.md) | The public roster and identifier join passed locally. Authenticated data pilot pending the Upstox Analytics Token. |
| 2. Architecture | [Ownership](architecture.md), [interfaces](contracts.md), [rollback](migration.md) | System A bookmarked locally before edits. |
| 3. Acceptance | [Acceptance](acceptance.md), [fixture](replay-cases.md), [costs](costs.md) | Offline acceptance cases specified. |
| 4. Implementation | [Implementation](implementation.md) | Paper runtime, scheduler, price and filing adapters, journal, dashboard, Dhan controls and replay implemented and verified offline. |
| 5. Evaluation | [Scorecard](paper-scorecard.md), [review](review-log.md) | Synthetic acceptance passed. The paper pilot needs real forward observations and benchmark levels. |
| 6. Release | [Runbook](runbook.md) | The Linux container, restart with mounted storage and isolated Mongo recovery passed locally. Hosted cutover and external monitoring delivery are pending. Dhan requires the operator's later release. |

Source checkout was clean except for the operator's redesign plan. The local annotated tag `system-a-known-good-2026-12-02` resolves to `636164aa8ec5937eca054c6bb321be18a63081b0`. Work takes place on `nexus-paper-redesign`. The separate backend Hugging Face checkout began at `e2730d6`. Historical research branches and broker records are outside the cleanup scope.

## Resume here

1. Use the tip of `nexus-paper-redesign` for the implemented checkpoint. Run `python -m pytest -q -p no:cacheprovider` at the root and `python -m nexus_next.research.replay --demo` from `backend`. The recorded synthetic ending cash for each book is ₹51,216.49.
2. The local environment had Groq and Gemini keys. The Upstox Analytics Token, FreeModel key and new operator token were missing. The authenticated probe returned `awaiting_credentials`. The separate `--universe` probe found 501 official constituents and mapped 495 through the public Upstox instrument master. Run both probes from the intended Space, inspect adjusted-price semantics, and record storage recovery there. Synthetic rosters are for offline replay.
3. The release archive command in the runbook exports the committed backend and prints its checksum. The Linux image passed private API and mounted SQLite restart checks. The recovery suite passed against an isolated local MongoDB instance. The existing remote MongoDB route answered a ping and rejected a collection listing in an isolated namespace with code 8000. Verify a valid dedicated `NEXUS_MONGO_URI` or mounted durable storage from the intended Space before cutover. Hosting still runs the existing deployment.
4. After an isolated hosted paper cutover, monitor real sessions and record matched benchmark returns and actual expenses. Hosted session count from this work is zero. Longer-history research candidates, real provider comparison and supervised broker execution require measured data. The Dhan route is disarmed by default.
