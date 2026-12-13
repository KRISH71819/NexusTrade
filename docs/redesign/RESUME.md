# Implementation handoff

Use [Main Paper, evidence and Dhan Live](adaptive.md) for current operations. The earlier implementation history below documents the original rollout.

The [swing paper strategy handoff](swing-paper.md) records the news, technical and macro rules, capital-aware sizing and operator-approved promotion.

Start here. The target is a private cash-equity paper pilot on Hugging Face. The operator requested implementation on 2 December 2026. The design record is [the redesign plan](../BACKEND_REDESIGN_PLAN.md).

| Phase | Record | Status |
| --- | --- | --- |
| 1. Specification and data | [Specification](spec.md), [data contract](data-contract.md), [experiments](experiment-registry.md) | The public roster and authenticated after-close Upstox checks passed. First open-session depth remains to be observed. |
| 2. Architecture | [Ownership](architecture.md), [interfaces](contracts.md), [rollback](migration.md) | System A is tagged on GitHub. Its encrypted document archive passed an isolated restore before cutover. |
| 3. Acceptance | [Acceptance](acceptance.md), [fixture](replay-cases.md), [costs](costs.md) | Offline acceptance cases specified. |
| 4. Implementation | [Implementation](implementation.md) | Paper runtime, scheduler, price and filing adapters, journal, dashboard, Dhan controls and replay implemented and verified offline. |
| 5. Evaluation | [Scorecard](paper-scorecard.md), [review](review-log.md) | Synthetic acceptance passed. The paper pilot needs real forward observations and benchmark levels. |
| 6. Release | [Runbook](runbook.md) | Space commit `bf6ef19` is running in Paper mode with the dedicated Atlas journal. Off-host monitoring delivery and Dhan activation have separate prerequisites. |

Source checkout was clean except for the operator's redesign plan. The local annotated tag `system-a-known-good-2026-12-02` resolves to `636164aa8ec5937eca054c6bb321be18a63081b0`. Work takes place on `nexus-paper-redesign`. The separate backend Hugging Face checkout began at `e2730d6`. Historical research branches and broker records are outside the cleanup scope.

## Original rollout notes

1. Use the tip of `nexus-paper-redesign` for the implemented checkpoint. Run `python -m pytest -q -p no:cacheprovider` at the root and `python -m nexus_next.research.replay --demo` from `backend`. The recorded synthetic ending cash for each book is ₹51,216.49.
2. The local Upstox token passed the authenticated stock, index, news, corporate-action and calendar probe after market close. The public roster contained 501 constituents and mapped 495 through the Upstox instrument master. With the official 3 December closes, the preflight for 4 December ranked 483 of 501 constituents and reported no snapshot issues. FreeModel Astra, the Groq weekly reviewer and the Gemini filing route responded to synthetic checks. Check the first open-session Upstox depth and any simulated fills on the hosted worker. See the [data contract](data-contract.md) for the candle basis and close fallback.
3. The release archive command in the runbook exports the committed backend and prints its checksum. The Linux image passed private API and mounted SQLite restart checks. All 39 tests passed with isolated MongoDB. The corrected Atlas role passed the write, read, delete and index checks in `nexus_redesign`. The hosted API confirmed durable storage, both private books, decision endpoints and a healthy Paper scheduler. Before switching the Space, the System A archive was encrypted with a Windows DPAPI-protected key and restored into a local disposable MongoDB. The restore matched the source counts across all 32 collections and 717,269 documents.
4. Monitor forward sessions and record matched benchmark returns and actual expenses. The cutover was after the close, so the first eligible hosted session is Friday, 4 December 2026, with the 09:30–10:00 IST entry window. Verify quote depth and the first decision together in Rankings. Longer-history research candidates, real provider comparison and supervised broker execution require measured data. The Dhan route is disarmed by default.
5. The [frontend review](frontend-review.md) records the chart-first workspace, read-only market endpoints, decision evidence and tested operator flows. The Kilo workspace, including its local plans and detached copies, is archived under `.nexus/archives/kilo-2026-12-03`.
6. The Space is on CPU Basic. Hugging Face can suspend idle CPU Basic Spaces after an extended period. Verify the worker is awake before the first session after a long closure. A monitor credential was unavailable in this checkout, so off-host alert delivery remains unverified. [Hugging Face sleep settings](https://huggingface.co/docs/hub/spaces-gpus#sleep-time)
