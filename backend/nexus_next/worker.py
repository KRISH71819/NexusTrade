from copy import deepcopy
from datetime import datetime, timedelta

from .domain import IST, Snapshot, utcstamp
from .execution.closing import quantities
from .execution.costs import LATENCY_MS, TARIFF
from .execution.paper import cancel, match
from .execution.reconcile import corporate_actions
from .journal import Event, new_book
from .portfolio import propose, reductions
from .policy import ADAPTIVE, BASE, PAPER_ONLY, valid_parameters
from .protection import assess, intervene
from .risk import mark
from .signals import adaptive
from .signals.breakout import BREAKOUT, protect, scan
from .signals.regime import analyze
from .signals.swing import MONTHLY, WEEKLY, event_reductions, is_swing, targets

BOOKS = ("paper", "weekly", "swing", "swing-technical", "momentum-reference", "previous-paper")


def comparison_seed(book, prior):
    """Capture the pre-trade portfolio for the two isolated research controls."""
    seed = {key: deepcopy(value) for key, value in book.items()
            if key not in {"breakout_seed", "adaptive", "entries_authorized", "risk_summary"}}
    seed.update(cadence="monthly", strategy=MONTHLY, watermark="")
    if prior:
        seed.update(equity=prior["equity"], prior_equity=prior["equity"])
    return seed


class PortfolioWorker:
    def __init__(self, store, capital=100_000_000, *, forward=False, single_paper=False,
                 reference=False, research=None, model=None, latency_ms=LATENCY_MS):
        if forward and (reference or research is not None or model is not None or latency_ms != LATENCY_MS):
            raise ValueError("Research overrides are disabled on the forward worker")
        if research is not None and not valid_parameters(research, research=True):
            raise ValueError("Invalid research strategy")
        self.store = store
        self.capital = capital
        self.forward = forward
        self.single_paper = single_paper
        self.adaptive = single_paper and not reference
        self.research = research
        self.model = model
        self.latency_ms = latency_ms

    def archive(self, now):
        for name in BOOKS[1:]:
            if not self.store.read(name)[1]:
                continue

            def apply(book, events):
                if book.get("archived_at"):
                    return False
                for key in list(book["orders"]):
                    cancel(book, key, "Paper book archived", now, events)
                book["archived_at"] = utcstamp(now)
                events.append(Event.make("book_archived", now))
                return True

            self._change(name, apply)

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
        if action not in {"normal", "reduce_only", "stopped"} or name not in BOOKS:
            raise ValueError("Invalid control")
        if self.single_paper and name != "paper":
            raise ValueError("Archived paper books are read-only")
        if not self.store.read(name)[1]:
            raise ValueError("Book unavailable")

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
        if self.single_paper and name != "paper":
            raise ValueError("Archived paper books are read-only")
        if name not in BOOKS or not self.store.read(name)[1]:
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
                risk_base=book["equity"],
                closing_peak=book["equity"],
                protection_floor=0,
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
        *,
        strategy=None,
        swing=None,
        transition=None,
        intraday=None,
        prices=None,
        approval=None,
        forward_result=None,
        official=None,
        auction_keys=None,
        recording_ok=True,
    ):
        if now.tzinfo is None or name not in BOOKS:
            raise ValueError("Invalid book or time")
        if not session or session.day != now.astimezone(IST).date() or (self.single_paper and name != "paper"):
            return self.store.read(name)[1]

        loaded_marks = official or {}

        def apply(book, events):
            day = str(session.day)
            stamp = utcstamp(now)
            if (
                stamp <= book.get("watermark", "")
                or now < session.opens - timedelta(minutes=30)
                or (
                    book["last_close"] == day and not book["orders"]
                    and (not self.single_paper or book["cadence"] == "signals")
                )
            ):
                return False
            # An account restart can commit after the runtime reads the close
            # register. A retry must use only marks from this account period.
            started = book.get("paper_started_at")
            official = ({d: row for d, row in loaded_marks.items() if row.get("watermark", "") >= started}
                        if started else loaded_marks)
            previous_risk = book["risk"]
            actual = book.get("strategy", WEEKLY if name == "weekly" else MONTHLY)
            chosen = strategy or actual
            held = set(book["positions"])
            issues = (
                snapshot.issues(session, now, held)
                if snapshot
                else ["waiting for prior-session snapshot"]
            )
            trial = approval or {}
            failed = bool(forward_result and forward_result.get("id") == trial.get("id")
                          and not forward_result.get("passed") and forward_result.get("complete"))
            selected = self.research or trial.get("binding", {}).get("parameters", BASE)
            model = self.model if self.research is not None else trial.get("model")
            active = False
            market, strengths = None, {}
            data = intraday or {}
            if self.single_paper:
                if book["cadence"] != "signals":
                    for key in list(book["orders"]):
                        cancel(book, key, "Scheduled allocation retired", now, events)
                    book.update(cadence="signals", strategy="signal-monitoring",
                                review_gate=None, breakout_attempts={})
                    for key, position in book["positions"].items():
                        candidate = next((r for r in snapshot.rows if r.member.key == key), None) if snapshot else None
                        width = max(0.02, min(0.10, 2 * candidate.volatility / 252**0.5)) if candidate else 0.05
                        position.update(inherited=True, inherited_stop=round(position["mark"] * (1 - width)))
                    events.append(Event.make("strategy_transition", now, previous=actual,
                                             strategy="signal-monitoring", action="consolidation"))
                if self.adaptive:
                    book.update(adaptive=True, policy_version=ADAPTIVE, tariff=TARIFF)
                    if self.research is not None:
                        book["strategy"] = ADAPTIVE
                    elif book["strategy"] == BREAKOUT:
                        book["strategy"] = "signal-monitoring"
                    paper_only = trial.get("kind") == PAPER_ONLY
                    # The paper-only run uses the frozen intraday rules while the
                    # recorder gathers evidence. Missing evidence still cannot qualify a day.
                    permitted = bool(self.forward and approval and not failed
                                     and day > trial["approved_day"] and day >= trial.get("start_day", "")
                                     and (paper_only or recording_ok))
                    prior = (official or {}).get(str(session.prior))
                    can_start = (permitted and not issues and (not book.get("last_close") or prior)
                                 and session.opens <= now < session.closes)
                    if can_start and book.get("breakout_approval") != approval["id"]:
                        seed = comparison_seed(book, prior)
                        book.update(strategy=ADAPTIVE, breakout_started=day, breakout_approval=approval["id"],
                                    breakout_seed=seed, trial_parameters=selected,
                                    trial_kind=trial.get("kind", "validated"), comparison_day=day)
                        events.append(Event.make("strategy_transition", now, previous=actual,
                                                 strategy=ADAPTIVE, action="paper-trial", trial_kind=book["trial_kind"],
                                                 approval=approval["id"], reason=approval["reason"]))
                    elif (can_start and paper_only and book.get("comparison_day") != day
                          and book["strategy"] == ADAPTIVE):
                        # After a recorder gap, the controls need the actual holdings
                        # before the next session's first order. Never infer them from
                        # the closing balance or replace the paper portfolio.
                        if (not book.get("orders") and (book["last_session"] != day or not book.get("daily_turnover"))
                                and all(p.get("inherited") for p in book["positions"].values())):
                            events.append(Event.make("comparison_open", now, day=day, trial_id=approval["id"],
                                                     seed=comparison_seed(book, prior)))
                        book["comparison_day"] = day
                    active = book["strategy"] == ADAPTIVE
                    authorized = self.research is not None or (permitted and approval["id"] == book.get("breakout_approval"))
                    book["entries_authorized"] = bool(active and authorized)
                    if active and not authorized:
                        selected, model = BASE, None
                    if official:
                        cutoff = book.get("risk_rearmed_at", "")
                        verified = [d["equity"] for d in official.values()
                                    if d["day"] < day and d["watermark"] > cutoff]
                        book["closing_peak"] = max([book.get("closing_peak", book["initial"]), *verified])
                elif (approval and book["strategy"] != BREAKOUT and now < session.closes
                      and day > approval["approved_day"] and now >= session.opens):
                    seed = {key: deepcopy(value) for key, value in book.items() if key != "breakout_seed"}
                    seed.update(cadence="monthly", strategy=MONTHLY, watermark="")
                    book.update(strategy=BREAKOUT, breakout_started=day, breakout_approval=approval["id"])
                    book["breakout_seed"] = seed
                    events.append(Event.make("strategy_transition", now, previous="signal-monitoring",
                                             strategy=BREAKOUT, action="paper-trial",
                                             reason=approval["reason"]))
                actual = chosen = book["strategy"]
            if is_swing(chosen) and not swing:
                issues.append("Waiting for finalized swing indicators")
            if chosen != actual and (
                not transition or issues or not session.window(now)
                or book["control"] != "normal" or book["risk"] != "normal" or book["orders"]
            ):
                return False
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
                    prior_equity=(official or {}).get(str(session.prior), {}).get("equity", book["equity"]),
                    daily_turnover=0,
                    opening_fees=book["fees"],
                    session_slippage=0,
                    session_spread=0,
                    reduced={},
                    **({"breakout_attempts": {}, "breakout_valid_scans": 0, "prior_breakouts": {},
                        "entered": {}, "closing_risk": False, "gross_seconds": 0.0, "gross_fraction": 0.0,
                        "gross_clock": session.opens.isoformat(), "session_drawdown": 0.0, "restricted": False}
                       if self.single_paper else {}),
                )
                if book["risk"] == "daily_halt":
                    book["risk"] = "normal"
                if self.adaptive:
                    book.pop("breakout_status", None)
            in_market = session.observing(now)
            if self.adaptive:
                if (official or {}).get(str(session.prior)):
                    book["prior_equity"] = official[str(session.prior)]["equity"]
                if (self.forward and book.get("last_close") and book["last_close"] == str(session.prior)
                        and str(session.prior) not in (official or {})):
                    issues.append("Official prior close pending")
                if active and not book["entries_authorized"]:
                    issues.append("Forward evaluation requires review" if failed else
                                  "Paper permission or evidence requires review")
                if issues:
                    book["entries_authorized"] = False
                market, strengths = analyze(snapshot, prices, data, now, selected["exposure"], actions)
                if in_market and now < session.closes:
                    book["market"] = market
            if issues or (failed and self.single_paper):
                for key, order in list(book["orders"].items()):
                    if order["side"] == "BUY":
                        cancel(book, key, "Forward evaluation requires review" if failed else "market inputs incomplete", now, events)
            action_ready = book["actions_through"] == day
            if chosen != actual and not action_ready:
                return False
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
            valuation_fresh = fresh
            if not action_ready and book["positions"]:
                for key in list(book["orders"]):
                    cancel(book, key, "entitlements unresolved", now, events)
            event_reductions(
                book, swing, quotes, session, now, events,
                action_ready and not issues,
            )
            if self.adaptive and action_ready:
                adaptive.protect(book, data, quotes, prices, market, strengths, session, now,
                                 events, selected, active, fresh)
            elif self.single_paper and action_ready:
                protect(book, intraday or {}, quotes, snapshot, prices, session, now, events)
            match(book, quotes, session, now, events, fresh, prices=prices, market=market,
                  auction_keys=auction_keys, latency_ms=self.latency_ms)
            if in_market and action_ready:
                valuation_fresh = mark(book, quotes, now)
                if valuation_fresh or any(
                    key in quotes and quotes[key].fresh(now) for key in book["positions"]
                ):
                    book["equity_mark"] = {
                        "day": day,
                        "at": stamp,
                        "fresh": valuation_fresh,
                    }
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
            if self.single_paper:
                if self.adaptive:
                    if active and in_market:
                        intervene(book, valuation_fresh)
                    if action_ready:
                        adaptive.scan(book, data, snapshot, prices, quotes, session, now, events,
                                      issues + ([] if valuation_fresh else ["Held quotes incomplete"]),
                                      selected, market, strengths, model=model,
                                      monitor_only=not book["entries_authorized"])
                    if in_market:
                        book["risk_summary"] = assess(book, prices, market, quotes)
                        book["restricted"] = bool(book.get("restricted") or book["risk_summary"]["risk_scale"] < 1)
                        if valuation_fresh:
                            book["session_drawdown"] = max(book.get("session_drawdown", 0),
                                                           1 - book["equity"] / max(1, book["peak"]))
                    # Carry forward the last known weight. An intraday strategy
                    # can be fully flat by the close despite taking daytime risk.
                    if session.opens <= now:
                        clock = min(now, session.closes)
                        last_clock = datetime.fromisoformat(book.get("gross_clock", session.opens.isoformat()))
                        book["gross_seconds"] = book.get("gross_seconds", 0.0) + (
                            max(0.0, (clock - last_clock).total_seconds()) * book.get("gross_fraction", 0.0))
                        book["gross_clock"] = utcstamp(clock)
                        book["gross_fraction"] = sum(p["qty"] * p["mark"] for p in book["positions"].values()) / max(1, book["equity"])
                elif action_ready:
                    scan(book, intraday or {}, snapshot, quotes, session, now, events,
                         issues + ([] if fresh else ["Held quotes incomplete"])
                         + (["Forward evaluation requires review"] if failed else []),
                         monitor_only=chosen != BREAKOUT)
                book.update(
                    status="monitoring" if not issues else "incomplete_data",
                    reason=", ".join(issues) or (
                        "Forward evaluation requires review" if failed else
                        book.get("breakout_status", "Scanning for intraday signals") if chosen in (BREAKOUT, ADAPTIVE)
                        else "Waiting for the scheduled paper start" if approval
                        else "Monitoring signals until a paper strategy is selected"
                    ),
                )
            period = (
                day if is_swing(chosen) else day[:7] if chosen == MONTHLY
                else str(session.day - timedelta(days=session.day.weekday()))
            )
            due_day = is_swing(chosen) or (session.month_first if chosen == MONTHLY else session.week_first)
            due = not self.single_paper and (
                chosen != actual or not book["formed"] or (due_day and period != book["review"])
            )
            window_start = session.review_opens
            normal_end = session.review_closes
            window_end = normal_end
            if is_swing(actual) and chosen == actual:
                window_end = max(normal_end, session.closes - timedelta(minutes=30))
            recovering = normal_end <= now < window_end
            expiry = None
            if recovering:
                expiry = min(now + timedelta(minutes=30), session.closes - timedelta(minutes=15))
            gate = {
                "day": day,
                "due": due,
                "opens": utcstamp(window_start),
                "closes": utcstamp(normal_end),
                "recovery_closes": utcstamp(window_end) if window_end > normal_end else None,
                "issues": issues[:],
                "quote_blockers": [],
                "state": "complete" if not due else "pending",
            }
            if due and now >= window_end:
                gate["state"] = "missed"
                previous = book.get("review_gate") or {}
                if previous.get("day") == day:
                    gate["quote_blockers"] = previous.get("quote_blockers", [])
            elif issues:
                gate["state"] = "data"
            elif due and (book["control"] != "normal" or book["risk"] != "normal"):
                gate["state"] = "restricted"
            elif due and now < window_start:
                gate["state"] = "scheduled"
            book["review_gate"] = None if self.single_paper else gate
            if self.single_paper:
                if quote := (intraday or {}).get("index"):
                    book["signal_index_mark"] = quote
            elif gate["state"] == "missed":
                blockers = len(gate["quote_blockers"])
                reason = " · ".join(issues) or (
                    f"Review window closed with {blockers} securities missing fresh quotes"
                    if blockers else "Review window has closed"
                )
                book.update(status="missed_window", reason=reason)
            elif issues:
                book.update(status="incomplete_data", reason=", ".join(issues))
                for k, o in list(book["orders"].items()):
                    if o["side"] == "BUY":
                        cancel(book, k, "incomplete market inputs", now, events)
            elif (
                due
                and window_start <= now < window_end
                and book["control"] == "normal"
                and book["risk"] == "normal"
            ):
                decision = {}
                plan = None
                reference_orders = None
                if swing:
                    plan = {**swing, "targets": targets(swing, book)}
                    comparison = swing.get("comparison")
                    if comparison:
                        reference = deepcopy(book)
                        alternate = {**comparison, "targets": targets(comparison, reference)}
                        reference_valid, _ = propose(
                            reference, comparison["snapshot"], quotes, session, now, [],
                            swing=alternate, expires=expiry,
                        )
                        if reference_valid:
                            reference_orders = order_quantities(reference)
                valid, reason = propose(
                    book, swing["snapshot"] if swing else snapshot,
                    quotes, session, now, events, trace=decision, swing=plan, expires=expiry,
                )
                if valid and reference_orders is not None:
                    planned = order_quantities(book)
                    decision["policy_changes"] = sorted(
                        key for key in planned.keys() | reference_orders.keys()
                        if planned.get(key) != reference_orders.get(key)
                    )
                gate["quote_blockers"] = decision["blockers"]
                gate["state"] = "complete" if valid else "quotes"
                if valid:
                    if swing:
                        book["ranks"] = [
                            row.model_dump(mode="json") for row in swing["snapshot"].rows[:35]
                        ]
                    if chosen != actual:
                        book.update(
                            strategy=chosen, strategy_transition=transition["id"],
                            strategy_changes=transition["changes"],
                        )
                        events.append(Event.make(
                            "strategy_transition", now, previous=actual, strategy=chosen,
                            **transition,
                        ))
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
                            timing="recovery" if recovering else "scheduled",
                            snapshot=snapshot.id,
                            status=book["status"],
                            reason=reason,
                            strategy=chosen,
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
            elif book["status"] in {
                "awaiting_data",
                "incomplete_data",
                "missed_window",
            }:
                book.update(
                    status="monitoring",
                    reason="Waiting for the next eligible allocation",
                )
            if chosen != actual and book.get("strategy") != chosen:
                return False
            if in_market and fresh:
                if not active:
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
                        fresh=valuation_fresh,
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
                if self.single_paper and chosen in (BREAKOUT, ADAPTIVE):
                    expected_scans = max(1, (session.closes - session.opens) // timedelta(minutes=5)
                                         - (10 if chosen == ADAPTIVE else 7))
                    observed = observed and book.get("breakout_valid_scans", 0) >= expected_scans * 0.9
                    if chosen == ADAPTIVE:
                        observed = observed and recording_ok
                current = snapshot if snapshot and snapshot.day == session.day else None
                forward_observed = bool(
                    observed and self.forward and current and current.source == "Upstox"
                )
                book["last_close"] = day
                session_fees = book["fees"] - book.get("opening_fees", book["fees"])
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
                        strategy=chosen,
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
                        prior=str(current.prior) if current else None,
                        week_last=session.week_last,
                        snapshot=current.id if current else None,
                        eligible=len(current.rows) if current else None,
                        expected=current.expected if current else None,
                        issues=issues,
                        risk=book["risk"],
                        status=book["status"],
                        review_reason=book["reason"] if gate["due"] else None,
                        marks="last observed",
                        index=book["benchmark_close"],
                        turnover=book["daily_turnover"],
                        session_fees_paise=session_fees,
                        cost_stress_paise=session_fees + book.get("session_slippage", 0)
                        + book.get("session_spread", 0),
                        positions=len(book["positions"]),
                        **({"closing_quantities": quantities(book),
                            "signal_scans": book.get("breakout_valid_scans", 0),
                            "trial_start": book.get("breakout_started"),
                            "failed_exits": sum(bool(p.get("exit_due")) for p in book["positions"].values()),
                            "drawdown": book.get("session_drawdown", 0),
                            "restricted": book.get("restricted", False), "halted": book["risk"] != "normal",
                            "exposure": book.get("gross_seconds", 0) / (session.closes - session.opens).total_seconds(),
                            "overnights": sum(p.get("breakout", {}).get("carry_day") == day for p in book["positions"].values()),
                            "trial_id": book.get("breakout_approval"),
                            "trial_kind": book.get("trial_kind"),
                            "reconciled_holdings": bool(action_ready and current and current.prior == session.prior),
                            "inherited_positions": sum(p.get("inherited", False) for p in book["positions"].values())}
                           if self.single_paper else {}),
                    )
                )
            book["watermark"] = stamp
            return True

        result = self._change(name, apply)
        if transition and result.get("strategy_transition") != transition["id"]:
            return self.store.read(name)[1]
        return result


def order_quantities(book):
    return {key: (order["side"], order["qty"]) for key, order in book["orders"].items()}
