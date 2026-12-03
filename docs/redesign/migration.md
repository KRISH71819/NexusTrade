# Phase 2 · Migration and rollback

System A is bookmarked by the annotated local tag `system-a-known-good-2026-12-02` at `636164aa8ec5937eca054c6bb321be18a63081b0`. Inspect it with `git show --no-patch system-a-known-good-2026-12-02`. For an independent recovery checkout use `git worktree add --detach ../nexus-system-a-recovery system-a-known-good-2026-12-02`. The existing `restore-system-a` branch is also available. Git history retains V2 separately.

Use a new data namespace. Before a hosted handover export the current private database, checksum it and restore into a disposable destination. Quiesce the old writer, check outstanding orders and confirm the selected mode. To revert, quiesce the replacement, retain its journal, reconcile any open orders and deploy the tagged code against its original book. A checkout cannot reverse a real trade.
