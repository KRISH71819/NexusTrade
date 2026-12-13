"""Versioned swing rules. All inputs are frozen as of a decision timestamp."""

from collections import defaultdict
from datetime import date, datetime, timedelta
from math import ceil
from statistics import mean, median

from ..domain import IST
from ..execution.paper import cancel
from ..journal import Event
from ..portfolio import ENTRY_RANK, RETENTION_RANK, limit_price, minimum_swing_hold, submit_intent
from ..risk import MAX_POSITIONS, allocation_limits, scale
from .price import percentiles

MONTHLY = "monthly-momentum"
WEEKLY = "weekly-momentum"
TECHNICAL = "swing-technical"
SWING = "swing-v1"
RULE_CHANGES = {
    "guidance-pause-3": {"guidance_days": 3},
    "confirmation-volume-2": {"volume_multiple": 2.0},
}
CRITICAL = {"payment_default", "operating_suspension"}
DISCLOSURE_TYPES = CRITICAL | {
    "guidance_raise", "guidance_cut", "binding_award", "policy_restriction"
}


def is_swing(version):
    return version.startswith("swing-")


def price_inputs(snapshot, history, benchmark):
    index = sorted((b for b in benchmark if b.day <= snapshot.prior), key=lambda bar: bar.day)
    if len(index) < 253 or not snapshot.rows:
        return None
    days = [str(bar.day) for bar in index[-253:]]
    rows, sectors = {}, defaultdict(list)
    for candidate in snapshot.rows:
        key = candidate.member.key
        bars = sorted((b for b in history[key] if b.day <= snapshot.prior), key=lambda bar: bar.day)[-253:]
        if [str(b.day) for b in bars] != days:
            return None
        closes = [bar.adjusted for bar in bars]
        rows[key] = {
            "close": closes[-1],
            "prior_price": bars[-1].close,
            "returns_60": [round(right / left - 1, 10)
                           for left, right in zip(closes[-61:-1], closes[-60:])],
            "gaps_60": [round(b.open / b.close * b.adjusted / a.adjusted - 1, 10)
                        for a, b in zip(bars[-61:-1], bars[-60:]) if b.open],
            "sma50": mean(closes[-50:]),
            "below_two": all(
                closes[i] < mean(closes[i - 49 : i + 1]) for i in (251, 252)
            ),
            "relative": closes[-1] / closes[-64] - 1,
            "confirmations": {
                str(bars[i].day): [
                    closes[i] > closes[i - 1],
                    bars[i].volume / max(1, median(b.volume for b in bars[i - 20 : i])),
                ]
                for i in range(245, 253)
            },
        }
        sectors[candidate.member.sector].append(rows[key]["relative"])
    relative = {
        row.member.key: rows[row.member.key]["relative"] - median(sectors[row.member.sector])
        for row in snapshot.rows
    }
    ranks = percentiles(list(relative.values()))
    for key, value in relative.items():
        rows[key]["relative"] = value
        rows[key]["relative_percentile"] = ranks[value]
    return {
        "days": days,
        "rows": rows,
        "nifty_sma50": mean(bar.adjusted for bar in index[-50:]),
        "nifty_adjusted": index[-1].adjusted,
        "breadth": mean(row["close"] > row["sma50"] for row in rows.values()),
        "index_returns": [right.adjusted / left.adjusted - 1
                          for left, right in zip(index[-61:-1], index[-60:])],
    }


def known(record, cutoff):
    return (
        datetime.fromisoformat(record["published"]) <= cutoff
        and datetime.fromisoformat(record["first_seen"]) <= cutoff
        and datetime.fromisoformat(record["verified_at"]) <= cutoff
    )


def fundamentals(snapshot, records, cutoff):
    groups, latest, result = defaultdict(list), {}, {}
    for candidate in snapshot.rows:
        key = candidate.member.key
        eligible = [
            item for item in records
            if item["instrument"] == key and known(item, cutoff)
            and 0 <= (cutoff.date() - date.fromisoformat(item["period"])).days <= 185
        ]
        if not eligible:
            continue
        row = max(eligible, key=lambda item: (item["period"], item["published"]))
        latest[key] = row
        groups[candidate.member.sector].append((key, row["revenue_growth"], row["profit_growth"]))
    for rows in groups.values():
        revenues = percentiles([r for _, r, _ in rows])
        profits = percentiles([p for _, _, p in rows])
        for key, revenue, profit in rows:
            result[key] = mean((revenues[revenue], profits[profit])) if len(rows) > 1 else 0.5
    return result, latest


def observed_session(event, days, day):
    seen = max(
        datetime.fromisoformat(event[field]) for field in ("first_seen", "verified_at")
    ).astimezone(IST)
    return next((d for d in [*days, day] if d >= str(seen.date())), day)


def event_inputs(data, cutoff, settings, price, quarterly):
    if not settings:
        return {}, {}, {}
    days = price["days"]
    day = str(cutoff.astimezone(IST).date())
    age = {d: i for i, d in enumerate(reversed([*days, day]))}
    relevant = [
        e for e in data.get("events", []) if known(e, cutoff)
        and (cutoff - datetime.fromisoformat(e["published"])).days <= 21
    ]
    replaced = {e["supersedes"] for e in relevant if e.get("supersedes")}
    blocked, boost, critical = {}, {}, {}
    for item in sorted(relevant, key=lambda e: (e["published"], e["id"])):
        if item["id"] in replaced:
            continue
        kind = item["kind"]
        key = item.get("instrument") or item.get("sector")
        start = observed_session(item, days, day)
        elapsed = age[start]
        duration = settings["guidance_days"] if kind == "guidance_cut" else (
            2 if kind == "policy_restriction" else 5
        )
        item = {**item, "effective_session": start, "active_sessions": duration}
        if kind in CRITICAL and elapsed < 5:
            blocked[key] = item
            critical[key] = item
        elif kind in {"guidance_cut", "policy_restriction"}:
            if elapsed < (settings["guidance_days"] if kind == "guidance_cut" else 2):
                blocked[key] = item
        elif kind in {"guidance_raise", "binding_award"} and elapsed < 5:
            if key not in price["rows"]:
                continue
            if kind == "binding_award":
                revenue = quarterly.get(key, {}).get("ttm_revenue")
                if not revenue or item["amount_inr"] < 0.05 * revenue:
                    continue
            # Use the first close after the event was actionable. After-close
            # disclosures wait for the following finalized trading session.
            seen = max(
                datetime.fromisoformat(item[field]) for field in ("first_seen", "verified_at")
            )
            first = next(
                (d for d in days if d >= start and data.get("session_closes", {}).get(d)
                 and datetime.fromisoformat(data["session_closes"][d]) > seen),
                None,
            )
            confirmed = price["rows"][key]["confirmations"].get(first)
            if confirmed and confirmed[0] and confirmed[1] >= settings["volume_multiple"]:
                boost[key] = item
    return blocked, boost, critical


def market_context(price, macro, cutoff, prior):
    def available(key, max_age):
        item = macro.get(key)
        if not item or datetime.fromisoformat(item["first_seen"]) > cutoff:
            return None
        if (cutoff.date() - date.fromisoformat(item["day"])).days not in range(max_age + 1):
            return None
        return item

    us = available("sp500", 4)
    vix = available("india_vix", 5)
    expected_us = cutoff.astimezone(IST).date() - timedelta(days=1)
    while expected_us.weekday() >= 5:
        expected_us -= timedelta(days=1)
    domestic = price["nifty_adjusted"] < price["nifty_sma50"] and price["breadth"] < 0.4
    global_stress = bool(
        us and vix and us["day"] == str(expected_us) and vix["day"] == str(prior)
        and us["change"] <= -0.02 and vix["change"] >= 0.10
    )
    return {
        "domestic_stress": domestic,
        "global_stress": global_stress,
        "breadth": price["breadth"],
        "nifty": price["nifty_adjusted"],
        "nifty_sma50": price["nifty_sma50"],
        "sp500": us,
        "india_vix": vix,
        "brent": available("brent", 7),
        "usd_inr": available("usd_inr", 7),
        "policy": macro.get("policy", []),
        "buy_scale": 0.5 if domestic or global_stress else 1.0,
    }


def evaluate(snapshot, price, data, now, version, changes=()):
    if not snapshot or not price or snapshot.observed > now:
        return None
    settings = {"guidance_days": 2, "volume_multiple": 1.5}
    for change in changes:
        settings.update(RULE_CHANGES[change])
    technical = version == TECHNICAL
    fundamental, quarterly = fundamentals(snapshot, data.get("fundamentals", []), now)
    blocked, boost, critical = event_inputs(
        data, now, None if technical else settings, price, quarterly
    )
    macro = market_context(price, data.get("macro", {}), now, snapshot.prior)
    if technical:
        macro["buy_scale"] = 1.0
    data_rows, ranks = {}, []
    for row in snapshot.rows:
        key, sector = row.member.key, row.member.sector
        feature = price["rows"][key]
        company = 0.5 if technical else fundamental.get(key, 0.5)
        news = 0.10 if key in boost else 0
        score = 0.50 * row.score + 0.25 * feature["relative_percentile"] + 0.25 * company + news
        ranks.append(row.model_copy(update={"score": score}))
        data_rows[key] = {
            **{k: v for k, v in feature.items() if k not in ("confirmations", "returns_60", "gaps_60")},
            "momentum": row.score,
            "fundamentals": company,
            "financials": None if technical else quarterly.get(key),
            "news_points": news,
            "event": blocked.get(key) or blocked.get(sector) or boost.get(key),
            "entry_block": (
                "Verified disclosure blocks new buys" if key in blocked or sector in blocked
                else "Prior close is below or equal to the 50-day average"
                if feature["close"] <= feature["sma50"]
                else None
            ),
            "event_block": key in blocked or sector in blocked,
        }
    ranked = [
        row.model_copy(update={"rank": i})
        for i, row in enumerate(sorted(ranks, key=lambda row: (-row.score, row.member.key)), 1)
    ]
    return {
        "snapshot": snapshot.model_copy(update={"rows": ranked}),
        "rows": data_rows,
        "critical": critical,
        "market": macro,
        "version": version,
        "cutoff": now.isoformat(),
        "days": price["days"],
        "inputs": {
            "coverage": data.get("coverage", {}),
            "last_poll": data.get("last_poll"),
        },
    }


def targets(view, book):
    held = book["positions"]
    days = view["days"]
    rows = view["rows"]
    candidates = view["snapshot"].rows
    retained, protected, eligible = [], [], []
    for row in candidates:
        key = row.member.key
        if key in held:
            if minimum_swing_hold(held[key], days):
                protected.append(row)
                retained.append(row)
            elif row.rank <= RETENTION_RANK and not rows[key]["below_two"]:
                retained.append(row)
        elif not rows[key]["entry_block"]:
            eligible.append(row)
    slots, _, _ = allocation_limits(book)
    if slots < MAX_POSITIONS:
        return protected + [row for row in retained if row not in protected] + eligible[:ENTRY_RANK]
    return retained[:MAX_POSITIONS] + eligible[: max(0, MAX_POSITIONS - len(retained))]


def event_reductions(book, view, quotes, session, now, events, action_ready):
    if not view:
        return
    portfolio_reduction = book["risk"] == "reduce_only" or scale(book) < 1
    for key, order in list(book["orders"].items()):
        if order["side"] == "BUY" and view["rows"].get(key, {}).get("event_block"):
            cancel(book, key, "Verified disclosure blocks new buys", now, events)
        incident = order.get("disclosure_incident")
        if incident:
            if portfolio_reduction:
                cancel(book, key, "Portfolio reduction takes priority", now, events)
            elif view["critical"].get(key, {}).get("incident") != incident:
                cancel(book, key, "Disclosure expired or was corrected", now, events)
    if (
        book["control"] == "stopped" or portfolio_reduction
        or not action_ready or not session.continuous(now)
    ):
        return
    handled = book.setdefault("event_reductions", {})
    for key, item in view["critical"].items():
        position, quote = book["positions"].get(key), quotes.get(key)
        if not position or not quote or not quote.fresh(now):
            continue
        incident = item["incident"]
        if incident not in handled:
            handled[incident] = {"key": key, "quantity": ceil(position["qty"] / 2)}
            events.append(Event.make("disclosure_reduction", now, key=key, evidence=item,
                                     target_qty=handled[incident]["quantity"], version=view["version"]))
        desired = handled[incident]["quantity"]
        if position["qty"] <= desired or key in book["orders"]:
            continue
        tick = position["tick"]
        submit_intent(
            book, key, position["symbol"], position["sector"], desired - position["qty"],
            limit_price(quote, tick / 100, True),
            min(now + timedelta(minutes=5), session.closes - timedelta(minutes=15)),
            now, events,
            "verified " + item["kind"].replace("_", " "), tick,
            disclosure_incident=incident,
        )
