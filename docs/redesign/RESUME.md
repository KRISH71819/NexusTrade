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
2. The local Upstox token passed the authenticated stock, index, news, corporate-action and calendar probe after market close. The public roster contained 501 constituents and mapped 495 through the Upstox instrument master. With the official 3 December closes, the preflight for 4 December ranked 483 of 501 constituents and reported no snapshot issues. FreeModel Astra, the Groq weekly reviewer and the Gemini filing route responded to synthetic checks. The hosted credential and open-session depth checks are pending. See the [data contract](data-contract.md) for the candle basis and close fallback.
3. The release archive command in the runbook exports the committed backend and prints its checksum. The Linux image passed private API and mounted SQLite restart checks. The recovery suite passed against an isolated local MongoDB instance. The dedicated Atlas URI authenticated after credential encoding was corrected locally. Atlas returned code 8000 for find, insert, remove and createIndex on the redesign namespace. Confirm database-wide rights and test durable storage from the intended Space before switching the paper worker.
4. After an isolated hosted paper cutover, monitor real sessions and record matched benchmark returns and actual expenses. Hosted session count from this work is zero. Longer-history research candidates, real provider comparison and supervised broker execution require measured data. The Dhan route is disarmed by default.
5. The [frontend review](frontend-review.md) records the decision evidence and tested operator flows. The Kilo workspace, including its local plans and detached copies, is archived under `.nexus/archives/kilo-2026-12-03`.
