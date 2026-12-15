"""Synchronized replay through the same worker, with no access to a broker or a paper journal."""

from collections import Counter
from copy import deepcopy
from datetime import datetime

from ..domain import paise
from ..execution.costs import LATENCY_MS, TARIFF
from ..journal import new_book
from ..policy import ADAPTIVE, BASE
from ..signals.breakout import BREAKOUT
from ..signals.swing import MONTHLY, SWING, TECHNICAL, WEEKLY, evaluate
from ..worker import PortfolioWorker
from .tape import frames, require

REFERENCES = ("breakout_v1", "monthly", "weekly", "swing", "technical", "vwap", "orb")
LEGACY = {"monthly": MONTHLY, "weekly": WEEKLY, "swing": SWING, "technical": TECHNICAL}


class Scratch:
    """Single-owner memory for one variant, discarded after validation."""
    def __init__(self, book):
        self.book, self.rev, self.events = book, 1, []

    def read(self, name):
        return self.rev, self.book

    def commit(self, name, rev, book, events):
        if rev != self.rev:
            raise ValueError("Unexpected concurrent replay")
        self.book = book
        self.events.extend(events)
        self.rev += 1
        return True


def trade_labels(fills, signals, day, lots):
    """Account for partial fills and never subtract the spread/impact twice.

    The ridge forecasts a midpoint move. Its decision then subtracts the
    estimated round trip. Win labels use actual net simulated proceeds.
    """
    labels = []
    for fill in fills:
        key = fill["key"]
        signal = signals.get(fill["order_id"])
        if fill["side"] == "BUY":
            if not signal or not signal.get("features"):
                continue
            lot = lots.setdefault(key, {"features": signal["features"], "entry_day": day,
                                        "cost": 0, "proceeds": 0, "fees": 0, "qty": 0, "friction": 0})
            lot["qty"] += fill["qty"]
            lot["cost"] += fill["price"] * fill["qty"]
        elif key in lots:
            lot = lots[key]
            lot["proceeds"] += fill["price"] * fill["qty"]
            lot["qty"] -= fill["qty"]
        else:
            continue
        lot["fees"] += sum(fill["fees"].values())
        lot["friction"] += fill.get("slippage_paise", 0) + fill.get("spread_paise", 0)
        if not lot["qty"]:
            pnl = lot["proceeds"] - lot["cost"]
            labels.append({**lot, "exit_day": day, "gross": (pnl + lot["friction"]) / lot["cost"],
                           "net": (pnl - lot["fees"]) / lot["cost"]})
            del lots[key]
    return labels


class Simulator:
    def __init__(self, variant, capital, *, parameters=None, model=None, seed=None, latency=LATENCY_MS):
        self.variant = variant
        legacy = variant in LEGACY
        self.version = LEGACY.get(variant, SWING)
        self.name = {"weekly": "weekly", "swing": "swing", "technical": "swing-technical"}.get(variant, "paper")
        book = deepcopy(seed) if seed is not None else new_book(capital, "weekly" if variant == "weekly" else "monthly")
        book.update(tariff=TARIFF, adaptive=False, watermark="")
        if legacy:
            book.update(strategy=LEGACY[variant], cadence="weekly" if variant == "weekly" else "monthly")
        else:
            book.update(strategy=BREAKOUT if variant == "breakout_v1" else ADAPTIVE,
                        cadence="signals", breakout_attempts={})
        self.store = Scratch(book)
        research = None
        if not legacy and variant != "breakout_v1":
            research = {**BASE, "setup": variant} if variant in {"vwap", "orb"} else parameters or BASE
        self.worker = PortfolioWorker(self.store, capital, single_paper=not legacy, reference=variant == "breakout_v1",
                                      research=research, model=model, latency_ms=latency)
        self.rows, self.labels, self.lots = {}, [], {}
        self.peak = self.opening = book["equity"]
        self.max_loss = 0
        self.exposure_clock = None
        self.gross_integral = 0.0
        self.last_fraction = 0.0
        self.restricted = False

    def urgent(self, key, q, now):
        book = self.store.book
        if not q.fresh(now):
            return False
        if key in book["orders"]:
            return datetime.fromisoformat(book["orders"][key]["at"]) < q.at
        pos = book["positions"].get(key, {})
        plan = pos.get("breakout")
        price = paise(q.bid)
        return bool(pos.get("exit_due") or (pos.get("inherited_stop", 0) >= price)
                    or plan and (price <= plan["stop"] or not plan["trail"] and price >= plan["entry"] + plan["risk"]
                                 or not plan.get("trailing_only") and price >= plan["target"]))

    def tick(self, frame, views):
        now, session = frame["now"], frame["session"]
        legacy = self.variant in LEGACY
        swing = views.get(self.version)
        data = {**frame["data"], "swing": swing}
        book = self.worker.tick(self.name, session, frame["snapshot"], frame["quotes"], now,
                                frame["actions"], prices=frame["prices"], swing=swing,
                                intraday=None if legacy else data, auction_keys=frame["auction"])
        until = min(now, session.closes)
        if self.exposure_clock is None:
            self.exposure_clock = session.opens
        self.gross_integral += self.last_fraction * (until - self.exposure_clock).total_seconds()
        self.exposure_clock = until
        self.last_fraction = sum(p["qty"] * p["mark"] for p in book["positions"].values()) / max(1, book["equity"])
        self.restricted |= book.get("risk_summary", {}).get("risk_scale", 1) < 1
        if book.get("equity_mark", {}).get("fresh") and "official" not in frame:
            self.track(book["equity"])
        if "official" in frame:
            self.finish(book, frame)

    def track(self, level):
        self.peak = max(self.peak, level)
        self.max_loss = max(self.max_loss, 1 - level / self.peak)

    def finish(self, book, frame):
        day = str(frame["session"].day)
        official = frame["official"]
        events, self.store.events = self.store.events, []
        close = next((e.data for e in events if e.kind == "close"), None)
        require(close and close["day"] == day, "Missing replay close")
        invested = 0
        for key, pos in book["positions"].items():
            isin = key.split("|")[-1]
            require(isin in official["closes"], "Missing official price for a replay holding")
            pos["mark"] = paise(official["closes"][isin])
            invested += pos["mark"] * pos["qty"]
        equity = book["cash"] + invested + sum(r["value"] for r in book.get("receivables", []))
        require(equity > 0 and book["cash"] >= 0, "Unfunded portfolio")
        book["equity"] = equity
        book["closing_peak"] = max(book.get("closing_peak", book["initial"]), equity)
        book["peak"] = max(book["peak"], equity)
        self.track(equity)
        orders = {e.data["id"]: e.data for e in events if e.kind == "order" and e.data["status"] == "submitted"}
        fills = [e.data for e in events if e.kind == "fill"]
        signals = {e.data.get("order_id"): e.data for e in events if e.kind == "signal" and e.data.get("order_id")}
        # The original breakout records an order ID but has no predictor inputs.
        # Count every strategy's fills and costs, and build training examples
        # only from the adaptive engine that observed the matching features.
        if self.worker.adaptive:
            self.labels.extend(trade_labels(fills, signals, day, self.lots))
        filled_orders = {f["order_id"] for f in fills}
        failed_exits = sum(bool(p.get("exit_due")) for p in book["positions"].values())
        reasons = Counter(e.data.get("reason") for e in events if e.kind == "signal" and e.data.get("reason"))
        self.rows[day] = {
            "opening_equity": self.opening, "equity": equity, "invested": invested,
            "exposure": self.gross_integral / (frame["session"].closes - frame["session"].opens).total_seconds(),
            "restricted": self.restricted, "session_fees_paise": close["session_fees_paise"],
            "cost_stress_paise": close["cost_stress_paise"], "turnover": close["turnover"],
            "decisions": sorted((o["side"], o["key"], o["qty"]) for o in orders.values()),
            "observed": close["observed"] and close.get("status") != "missed_window",
            "failed_exits": failed_exits, "missed_orders": len(set(orders) - filled_orders),
            "orders": len(orders), "fills": len(fills), "drawdown": self.max_loss,
            "rejections": dict(reasons), "signals": len(signals),
            "halted": book["risk"] != "normal",
            "overnights": sum(bool(p.get("breakout", {}).get("carry_day") == day)
                              for p in book["positions"].values()),
            "positions": len(book["positions"]),
        }
        self.opening = equity
        self.exposure_clock = None
        self.gross_integral = 0.0
        self.restricted = False


def run(directories, simulators):
    """Reuse each causal market frame across all variants and account sizes."""
    required = {s.version for s in simulators} & {SWING, TECHNICAL}
    for folder in directories:
        previous, views = None, {}
        watched = set()

        def urgent(key, q, now):
            return key in watched and any(s.urgent(key, q, now) for s in simulators)
        for f in frames(folder, watch=urgent):
            identity = (f["snapshot"].id, id(f["context"]))
            if identity != previous:
                views = {version: evaluate(f["snapshot"], f["prices"], f["context"], f["now"], version)
                         for version in required}
                previous = identity
            for sim in simulators:
                if "urgent" in f and not any(sim.urgent(k, f["quotes"][k], f["now"]) for k in f["urgent"]):
                    continue
                sim.tick(f, views)
            watched.clear()
            for sim in simulators:
                watched.update(sim.store.book["positions"])
                watched.update(sim.store.book["orders"])
    return {s.variant: s.rows for s in simulators}
