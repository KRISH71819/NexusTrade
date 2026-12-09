"""Paper-only experiment enrollment, promotion evidence, and rollback."""

from copy import deepcopy
from datetime import date
from hashlib import sha256
import json
from math import prod

from ..journal import Event
from ..signals.swing import MONTHLY, RULE_CHANGES, SWING, TECHNICAL
from .evaluate import metrics

CONTROL = "paper-strategy"
MIN_SESSIONS = 60
MIN_CHANGED = 20


def seed(store, book, parent, version, track, now, changes=()):
    revision, old = store.read(book)
    if old and old.get("strategy_track") == track:
        return old
    source = store.read(parent)[1]
    if not source or source["orders"]:
        return None
    new = deepcopy(source)
    new.update(
        strategy=version, strategy_track=track, strategy_changes=list(changes),
        strategy_transition=None,
        strategy_seed_day=str(now.date()), initial=source["equity"],
        fees=0, turnover=0,
    )
    if version != source.get("strategy", MONTHLY):
        new.update(review="")
    event = Event.make("strategy_seed", now, parent=parent, version=version, track=track)
    if store.commit(book, revision, new, [event]):
        return new
    return None


def closes(store, name, since):
    return {
        row["day"]: row for row in store.events(name, "close", 1000)
        if row["day"] >= since and row.get("forward_observed")
        and row.get("opening_equity", 0) > 0 and row.get("equity", 0) > 0
    }


def net_series(rows, days, stress=False):
    result = [1.0]
    for day in days:
        row = rows[day]
        cost = row.get("cost_stress_paise", 0) if stress else 0
        result.append(result[-1] * (row["equity"] - cost) / row["opening_equity"])
    return result


def benchmark_total(store, rows, days):
    anchors = []
    for day in days:
        value = store.get(f"nifty500-tri/{day}")
        previous = store.get(f"nifty500-tri/{rows[day].get('prior')}")
        if not value or not previous:
            return None
        anchors.append(value["value"] / previous["value"])
    return prod(anchors) - 1 if anchors else None


def comparison(store, trial, parent="paper"):
    since = trial["start"]
    books = {"reference": closes(store, parent, since), "swing": closes(store, "swing", since)}
    needs_technical = trial.get("needs_technical", trial["version"] == SWING)
    if needs_technical:
        books["technical"] = closes(store, "swing-technical", since)
    days = sorted(set.intersection(*(set(rows) for rows in books.values())))
    decisive = {
        row["decision"]["session"]
        for row in store.events("swing", "review", 1000)
        if row.get("decision", {}).get("policy_changes")
    } | {
        row["at"][:10]
        for row in store.events("swing", "disclosure_reduction", 1000)
        if needs_technical
    }
    series = {key: net_series(rows, days) for key, rows in books.items()}
    stressed = {key: net_series(rows, days, stress=True)[-1] for key, rows in books.items()}
    values = {key: metrics(series[key]) for key in books}
    swing, reference = series["swing"], series["reference"]
    half = len(days) // 2
    each_half = swing[half] > reference[half] and (
        swing[-1] / swing[half] > reference[-1] / reference[half]
    )
    benchmark = benchmark_total(store, books["swing"], days)
    found_mismatches = (
        set(books["reference"]) | set(books["swing"])
    ) - set(days)
    def reconciled(name):
        return all(
            (audit := store.get(f"session-audit/{name}/{day}"))
            and audit["cash_reconciled"] for day in days
        )

    checks = {
        "matched_sessions": len(days) >= MIN_SESSIONS,
        "changed_decisions": len(decisive.intersection(days)) >= MIN_CHANGED,
        "both_halves": each_half,
        "cost_stress": stressed["swing"] > stressed["reference"],
        "drawdown": values["swing"]["max_drawdown_pct"] <= values["reference"]["max_drawdown_pct"],
        "technical_comparison": (
            "technical" not in series
            or (swing[-1] > series["technical"][-1] and stressed["swing"] > stressed["technical"])
        ),
        "benchmark_available": benchmark is not None,
        "reconciled": reconciled(parent) and reconciled("swing"),
    }
    return {
        "matched": len(days), "changed": len(decisive.intersection(days)),
        "start": since, "end": days[-1] if days else None, "checks": checks,
        "qualifies": all(checks.values()), "metrics": values,
        "stressed_net_pct": {key: round(100 * (value - 1), 4) for key, value in stressed.items()},
        "benchmark_pct": round(100 * benchmark, 4) if benchmark is not None else None,
        "unmatched_days": sorted(found_mismatches),
        "turnover_paise": {key: sum(rows[day]["turnover"] for day in days) for key, rows in books.items()},
        "fees_paise": {key: sum(rows[day].get("session_fees_paise", 0) for day in days)
                       for key, rows in books.items()},
        "mean_exposure_pct": {
            key: round(100 * sum(rows[d]["invested"] / rows[d]["equity"] for d in days) / len(days), 3)
            if days else None for key, rows in books.items()
        },
    }


class Strategies:
    def __init__(self, store):
        self.store = store

    def read(self):
        return self.store.read(CONTROL)[1] or {}

    def update(self, fn):
        for _ in range(5):
            revision, state = self.store.read(CONTROL)
            state = state or {"active": MONTHLY, "attempted": [], "changes": []}
            events = fn(state)
            if events is None or self.store.commit(CONTROL, revision, state, events):
                return state
        raise RuntimeError("Paper strategy registry changed concurrently")

    def enroll(self, session, now):
        state = self.read()
        trial = state.get("trial")
        queued = state.get("queued")
        if trial and not queued:
            return state
        source = self.store.read("paper")[1]
        if not source or source["orders"] or (
            source["last_session"] and source["last_close"] != str(session.prior)
        ):
            return state
        if not self.store.read("momentum-reference")[1]:
            if not seed(self.store, "momentum-reference", "paper", MONTHLY, "reference", now):
                return state
        version = queued["version"] if queued else SWING
        changes = queued["changes"] if queued else []
        needs_technical = state.get("active", MONTHLY) == MONTHLY
        start = str(session.day)
        track = f"{version}/{start}"
        if not seed(self.store, "swing", "paper", version, track, now, changes):
            return state
        if needs_technical and not seed(
            self.store, "swing-technical", "paper", TECHNICAL, track, now
        ):
            return state

        def apply(current):
            if current.get("trial") and not current.get("queued"):
                return None
            current.update(trial={"version": version, "start": start, "changes": changes,
                                  "status": "collecting", "track": track,
                                  "needs_technical": needs_technical}, queued=None)
            return [Event.make("experiment_started", now, version=version, start=start)]
        return self.update(apply)

    def assess(self, now):
        current = self.read()
        active_book = self.store.read("paper")[1]
        pending = current.get("transition")
        if not current or not active_book:
            return
        if pending and active_book.get("strategy_transition") == pending["id"]:
            self.finish(now)
            current = self.read()
        trial = current.get("trial")
        result = comparison(self.store, trial) if trial and trial["status"] == "collecting" else None
        reason = self.rollback_reason(current)
        if not result and not reason and not pending:
            return

        def apply(state):
            queued = state.get("transition")
            if queued and queued["action"] == "rollback":
                return None
            events = []
            if reason:
                if state.get("previous") != current.get("previous"):
                    return None
                version = state["previous"]["version"]
                state["transition"] = self.transition(
                    now, "rollback", version, state["previous"]["changes"], reason
                )
                state.pop("promotion_review", None)
                if state.get("trial"):
                    state["trial"]["status"] = "rejected"
                state["queued"] = None
                events.append(Event.make("strategy_queued", now, **state["transition"]))
            elif result and state.get("trial", {}).get("track") == trial["track"]:
                state["score"] = result
                if queued and queued.get("approval") and result["qualifies"]:
                    return events
                if queued:
                    state["transition"] = None
                    if queued.get("approval"):
                        events.append(Event.make(
                            "promotion_withdrawn", now, id=queued["id"], version=queued["version"],
                            status="withdrawn", reason="Latest forward evidence no longer passes the checks",
                        ))
                if result["qualifies"]:
                    state["promotion_review"] = self.promotion_review(trial, state["active"], result)
                else:
                    state.pop("promotion_review", None)
                    if result["matched"] >= 120 and all(
                        result["checks"][check] for check in
                        ("changed_decisions", "benchmark_available", "reconciled")
                    ):
                        state["trial"]["status"] = "rejected"
            elif queued and not queued.get("approval"):
                state["transition"] = None
            else:
                return None
            return events
        self.update(apply)

    @staticmethod
    def promotion_review(trial, active, score):
        evidence = json.dumps([trial["track"], active, score], sort_keys=True)
        return {
            "id": sha256(evidence.encode()).hexdigest()[:20],
            "track": trial["track"],
            "version": trial["version"],
            "from_version": active,
            "reason": "Forward returns, double-cost results, drawdown and reconciliation passed the checks.",
        }

    def approve_promotion(self, candidate_id, reason, now):
        reason = reason.strip()
        if not reason:
            raise ValueError("Enter the reason you are approving this strategy.")

        def apply(state):
            queued = state.get("transition") or {}
            if (queued.get("approval") or {}).get("candidate_id") == candidate_id:
                return None
            trial = state.get("trial") or {}
            score = state.get("score") or {}
            candidate = state.get("promotion_review") or {}
            if (
                queued or trial.get("status") != "collecting" or not score.get("qualifies")
                or candidate.get("id") != candidate_id
                or candidate != self.promotion_review(trial, state["active"], score)
            ):
                raise ValueError("This approval is no longer available. Review the latest strategy evidence.")
            pending = self.transition(now, "promotion", trial["version"], trial["changes"], candidate["reason"])
            pending["approval"] = {
                "candidate_id": candidate_id, "reason": reason, "at": now.isoformat(),
                "track": trial["track"], "from_version": state["active"], "score": score,
            }
            state["transition"] = pending
            state.pop("promotion_review", None)
            return [Event.make("promotion_approved", now, status="approved", **pending)]

        return self.update(apply).get("transition")

    @staticmethod
    def transition(now, action, version, changes, reason):
        digest = sha256(f"{now.isoformat()}/{action}/{version}".encode()).hexdigest()[:20]
        return {
            "id": digest, "action": action, "version": version, "changes": changes,
            "reason": reason, "queued_day": str(now.date()),
        }

    def prepare_transition(self, session, now):
        current = self.read()
        pending = current.get("transition")
        if not pending or pending["queued_day"] >= str(session.day):
            return None
        if pending["action"] == "promotion":
            approval = pending.get("approval") or {}
            trial = current.get("trial") or {}
            if (
                not approval or approval.get("track") != trial.get("track")
                or approval.get("from_version") != current["active"]
                or trial.get("status") != "collecting"
                or not current.get("score", {}).get("qualifies")
            ):
                return None
            source = self.store.read("paper")[1]
            if not source or source["control"] != "normal" or source["risk"] != "normal":
                return None
            if not seed(self.store, "previous-paper", "paper", current["active"],
                        f"{pending['id']}/{session.day}", now, current["changes"]):
                return None
        return pending

    def finish(self, now):
        book = self.store.read("paper")[1]
        def apply(state):
            pending = state.get("transition")
            if not pending or book.get("strategy_transition") != pending["id"]:
                return None
            if pending["action"] == "promotion":
                state["previous"] = {
                    "version": state["active"], "changes": state["changes"],
                    "since": book["last_session"],
                }
                state["trial"]["status"] = "promoted"
            else:
                state["previous"] = None
            state.update(active=pending["version"], changes=pending["changes"], transition=None)
            return [Event.make("strategy_applied", now, **pending)]
        return self.update(apply)

    def rollback_reason(self, current):
        previous = current.get("previous")
        if not previous:
            return None
        active = closes(self.store, "paper", previous["since"])
        prior = closes(self.store, "previous-paper", previous["since"])
        days = sorted(active.keys() & prior.keys())
        for day in active:
            audit = self.store.get(f"session-audit/paper/{day}")
            if audit and audit["cash_reconciled"] is False:
                return f"Verified cash reconciliation failure on {day}"
        delta = net_series(active, days)[-1] - net_series(prior, days)[-1]
        return "Active paper trails the prior strategy by two percentage points" if delta <= -0.02 else None

    def accept_proposal(self, note, now):
        proposal = note.get("proposal")
        def apply(state):
            if state.get("last_proposal_day") == note["day"]:
                return None
            state["last_proposal_day"] = note["day"]
            reason = None
            if proposal not in RULE_CHANGES:
                reason = "Proposal is outside the registered experiment rules"
            elif proposal in state["attempted"]:
                reason = "This rule change was already attempted"
            elif not state.get("trial") or (
                state["trial"]["status"] == "collecting"
                or state.get("transition") or state.get("queued")
            ):
                reason = "Waiting for the current paper experiment to finish"
            if reason:
                return [Event.make("experiment_proposal", now, proposal=proposal,
                                   status="deferred" if proposal in RULE_CHANGES else "rejected", reason=reason)]
            changes = [*state["changes"], proposal]
            state["attempted"].append(proposal)
            state["queued"] = {"version": SWING + "+" + "+".join(changes), "changes": changes}
            return [Event.make("experiment_proposal", now, proposal=proposal, status="queued")]
        self.update(apply)
