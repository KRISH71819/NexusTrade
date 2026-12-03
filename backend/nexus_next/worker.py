from datetime import timedelta

from .domain import IST, Snapshot, utcstamp
from .execution.paper import cancel, match
from .execution.reconcile import corporate_actions
from .journal import Event, new_book
from .portfolio import propose, reductions
from .risk import mark


class PortfolioWorker:
    def __init__(self, store, capital=100_000_000, *, forward=False):
        self.store = store
        self.capital = capital
        self.forward = forward

    def _change(self, name, fn):
        for attempt in range(5):
            rev, state = self.store.read(name)
            state = state or new_book(
                self.capital, "weekly" if name == "weekly" else "monthly"
            )
            events = []
            changed = fn(state, events)
            if not changed and rev:
                return state
            if self.store.commit(name, rev, state, events):
                return state
        raise RuntimeError("Book changed concurrently. Retry with fresh inputs.")

    def control(self, name, action, now):
        if action not in {"normal", "reduce_only", "stopped"} or name not in {
            "paper",
            "weekly",
        }:
            raise ValueError("Invalid control")

        def apply(book, events):
            book["control"] = action
            for key, order in list(book["orders"].items()):
                if action == "stopped" or (
                    action == "reduce_only" and order["side"] == "BUY"
                ):
                    cancel(book, key, "operator control", now, events)
            events.append(Event.make("control", now, action=action))
            return True

        return self._change(name, apply)

    def rearm(self, name, now):
        if name not in {"paper", "weekly"}:
            raise ValueError("Invalid paper book")

        def apply(book, events):
            if (
                book["risk"] != "reduce_only"
                or book["control"] != "reduce_only"
                or book["positions"]
                or book["orders"]
                or book.get("receivables")
                or book["cash"] <= 0
                or book["cash"] != book["equity"]
            ):
                raise ValueError(
                    "Select Reduce only and reconcile the paper book to cash before re-arming."
                )
            events.append(
                Event.make(
                    "risk_rearm", now, previous_peak=book["peak"], equity=book["equity"]
                )
            )
            book.update(
                prior_equity=book["equity"],
                peak=book["equity"],
                risk="normal",
                risk_rearmed_at=utcstamp(now),
            )
            return True

        return self._change(name, apply)

    def tick(
        self,
        name,
        session,
        snapshot: Snapshot | None,
        quotes,
        now,
        actions=None,
        session_peak=None,
    ):
        if now.tzinfo is None or name not in {"paper", "weekly"}:
            raise ValueError("Invalid book or time")
        if not session or session.day != now.astimezone(IST).date():
            return self.store.read(name)[1]

        def apply(book, events):
            day = str(session.day)
            stamp = utcstamp(now)
            if (
                stamp <= book.get("watermark", "")
                or now < session.opens - timedelta(minutes=30)
                or (book["last_close"] == day and not book["orders"])
            ):
                return False
            previous_risk = book["risk"]
            held = set(book["positions"])
            issues = (
                snapshot.issues(session, now, held)
                if snapshot
                else ["waiting for prior-session snapshot"]
            )
            if "actions_through" not in book:
                book["actions_through"] = book["last_session"] or day
            if (
                snapshot
                and snapshot.day == session.day
                and snapshot.prior == session.prior
                and snapshot.observed <= now
                and held <= {row.member.key for row in snapshot.rows}
            ):
                reconciled, reason = corporate_actions(
                    book, actions or {}, session, now, events
                )
                if not reconciled:
                    issues.append(reason)
            if book["last_session"] != day:
                for k in list(book["orders"]):
                    cancel(book, k, "previous session ended", now, events)
                book.update(
                    last_session=day,
                    prior_equity=book["equity"],
                    daily_turnover=0,
                    reduced={},
                )
                if book["risk"] == "daily_halt":
                    book["risk"] = "normal"
            in_market = session.observing(now)
            if issues:
                for key, order in list(book["orders"].items()):
                    if order["side"] == "BUY":
                        cancel(book, key, "market inputs incomplete", now, events)
            action_ready = book["actions_through"] == day
            if (
                in_market
                and action_ready
                and session_peak
                and session_peak[:2] == (day, book.get("risk_rearmed_at"))
            ):
                book["peak"] = max(book["peak"], session_peak[2])
            fresh = (
                mark(book, quotes, now)
                if in_market and action_ready
                else not book["positions"]
            )
            if not action_ready and book["positions"]:
                for key in list(book["orders"]):
                    cancel(book, key, "entitlements unresolved", now, events)
            match(book, quotes, session, now, events, fresh)
            if in_market and action_ready:
                mark(book, quotes, now)
            if snapshot and snapshot.id != book["snapshot"]:
                book.update(
                    snapshot=snapshot.id,
                    source=snapshot.source,
                    ranks=[c.model_dump(mode="json") for c in snapshot.rows[:35]],
                    benchmark_close=snapshot.index_close,
                )
                events.append(
                    Event.make(
                        "snapshot",
                        now,
                        snapshot=snapshot.id,
                        expected=snapshot.expected,
                        eligible=len(snapshot.rows),
                        issues=issues,
                    )
                )
            period = (
                day[:7]
                if name == "paper"
                else str(session.day - timedelta(days=session.day.weekday()))
            )
            due_day = session.month_first if name == "paper" else session.week_first
            due = not book["formed"] or (due_day and period != book["review"])
            window_start = session.opens + timedelta(minutes=15)
            window_end = min(
                session.opens + timedelta(minutes=45),
                session.closes - timedelta(minutes=15),
            )
            gate = {
                "day": day,
                "due": due,
                "opens": utcstamp(window_start),
                "closes": utcstamp(window_end),
                "issues": issues[:],
                "quote_blockers": [],
                "state": "complete" if not due else "pending",
            }
            if issues:
                gate["state"] = "data"
            elif due and (book["control"] != "normal" or book["risk"] != "normal"):
                gate["state"] = "restricted"
            elif due and now < window_start:
                gate["state"] = "scheduled"
            elif due and now >= window_end:
                gate["state"] = "missed"
            book["review_gate"] = gate
            if issues:
                book.update(status="incomplete_data", reason=", ".join(issues))
                for k, o in list(book["orders"].items()):
                    if o["side"] == "BUY":
                        cancel(book, k, "incomplete market inputs", now, events)
            elif (
                due
                and session.window(now)
                and book["control"] == "normal"
                and book["risk"] == "normal"
            ):
                decision = {}
                valid, reason = propose(
                    book, snapshot, quotes, session, now, events, trace=decision
                )
                gate["quote_blockers"] = decision["blockers"]
                gate["state"] = "complete" if valid else "quotes"
                if valid:
                    gate["due"] = False
                book.update(
                    reason=reason,
                    status=("submitted" if book["orders"] else "valid_no_trade")
                    if valid
                    else "incomplete_data",
                )
                if valid:
                    book.update(review=period, formed=True, reviews=book["reviews"] + 1)
                    if self.forward and snapshot.source == "Upstox":
                        book["forward_reviews"] = book.get("forward_reviews", 0) + 1
                    opening_gross = sum(
                        pos["mark"] * pos["qty"] for pos in book["positions"].values()
                    )
                    planned_change = sum(
                        order["limit"]
                        * order["qty"]
                        * (1 if order["side"] == "BUY" else -1)
                        for order in book["orders"].values()
                    )
                    events.append(
                        Event.make(
                            "review",
                            now,
                            period=period,
                            snapshot=snapshot.id,
                            status=book["status"],
                            reason=reason,
                            targets=len(book["orders"]),
                            decision=decision,
                            intended_exposure_pct=round(
                                100
                                * max(0, opening_gross + planned_change)
                                / max(1, book["equity"]),
                                3,
                            ),
                        )
                    )
            elif due and now >= session.opens + timedelta(minutes=45):
                book.update(status="missed_window", reason="Entry window has closed")
            elif book["status"] in {
                "awaiting_data",
                "incomplete_data",
                "missed_window",
            }:
                book.update(
                    status="monitoring",
                    reason="Waiting for the next eligible allocation",
                )
            if in_market and fresh:
                reductions(book, quotes, session, now, events)
                if not issues and any(q.fresh(now) for q in quotes.values()):
                    book["last_qualified_session"] = day
            if book["risk"] != previous_risk:
                events.append(
                    Event.make(
                        "risk",
                        now,
                        previous=previous_risk,
                        state=book["risk"],
                        equity=book["equity"],
                    )
                )
            bucket = f"{day}/{now.astimezone(IST).strftime('%H')}/{now.minute // 5}"
            if in_market and bucket != book["last_bucket"]:
                book["last_bucket"] = bucket
                events.append(
                    Event.make(
                        "equity",
                        now,
                        equity=book["equity"],
                        cash=book["cash"],
                        fresh=fresh,
                        fees=book["fees"],
                        snapshot=book["snapshot"],
                    )
                )
            close_due = now >= session.closes + timedelta(minutes=60)
            if close_due and book["last_close"] != day:
                # Persist the latest observed mark. Official closing marks are separate.
                known = all(
                    book["quote_times"].get(k, "")[:10] == day
                    for k in book["positions"]
                )
                observed = (
                    not issues and book.get("last_qualified_session") == day and known
                )
                current = snapshot if snapshot and snapshot.day == session.day else None
                forward_observed = bool(
                    observed and self.forward and current and current.source == "Upstox"
                )
                book["last_close"] = day
                book["valid_sessions"] += int(forward_observed)
                invested = sum(
                    position["qty"] * position["mark"]
                    for position in book["positions"].values()
                )
                events.append(
                    Event.make(
                        "close",
                        now,
                        day=day,
                        engine=book["engine"],
                        equity=book["equity"],
                        opening_equity=book["prior_equity"],
                        cash=book["cash"],
                        invested=invested,
                        receivables=sum(
                            r["value"] for r in book.get("receivables", [])
                        ),
                        fees=book["fees"],
                        observed=observed,
                        forward_observed=forward_observed,
                        source=current.source if current else None,
                        snapshot=current.id if current else None,
                        eligible=len(current.rows) if current else None,
                        expected=current.expected if current else None,
                        issues=issues,
                        risk=book["risk"],
                        status=book["status"],
                        marks="last observed",
                        index=book["benchmark_close"],
                        turnover=book["daily_turnover"],
                        positions=len(book["positions"]),
                    )
                )
            book["watermark"] = stamp
            return True

        return self._change(name, apply)
