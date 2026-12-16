"""Finite entry experiments. No generated code, order sizing or exit overrides."""

from datetime import timedelta
from math import sqrt

from ..data.phases import exit_start
from ..domain import paise

# Versioned with the strategy build. Free-form model text cannot supply thresholds.
RULES = {
    "baseline": (),
    "fresh": ("fresh",),
    "sector": ("sector",),
    "fresh_sector": ("fresh", "sector"),
    "volume": ("volume",),
    "time": ("time",),
    "volume_time": ("volume", "time"),
    "weak": ("weak",),
    "clock": ("clock", "time"),
    "guard": ("clock", "time", "weak"),
    "patient": ("patient",),
    "guard_patient": ("clock", "time", "weak", "patient"),
    "guard_fresh": ("clock", "time", "weak", "fresh"),
    "guard_sector": ("clock", "time", "weak", "sector"),
    "guard_volume": ("clock", "time", "weak", "volume"),
    "guard_spread": ("clock", "time", "weak", "spread"),
    "guard_cost": ("clock", "time", "weak", "cost"),
    "guard_hold": ("clock", "time", "weak", "hold"),
    "guard_strength": ("clock", "time", "weak", "strength"),
    "guard_breadth": ("clock", "time", "weak", "breadth"),
    "guard_patient_hold": ("clock", "time", "weak", "patient", "hold"),
}
LABELS = {
    "baseline": "Original entries",
    "fresh": "Fresh opening-high cross",
    "sector": "Positive sector",
    "fresh_sector": "Fresh cross and positive sector",
    "volume": "2x breakout volume",
    "time": "At least 30 minutes left",
    "volume_time": "2x volume and 30 minutes left",
    "weak": "Skip weak markets",
    "clock": "Time-adjusted costs and 30 minutes left",
    "guard": "Time and market checks",
    "patient": "Patient limit",
    "guard_patient": "Checks + patient limit",
    "guard_fresh": "Checks + fresh cross",
    "guard_sector": "Checks + positive sector",
    "guard_volume": "Checks + 2x breakout volume",
    "guard_spread": "Checks + spread at most 5 bps",
    "guard_cost": "Checks + 3x costs",
    "guard_hold": "Checks + bid holds the trigger",
    "guard_strength": "Checks + rising five-minute close",
    "guard_breadth": "Checks + at least 45% advancers",
    "guard_patient_hold": "Checks + patient limit and bid confirmation",
}
# Replay-only controls. Keep the exact same fresh-cross filter on each side.
PAPER_RULE = "guard_fresh"
SHADOW = {"shadow_wait": "wait_open", "shadow_index": "positive_index", "shadow_bid": "patient"}
for _name, _filter in SHADOW.items():
    RULES[_name] = (*RULES[PAPER_RULE], _filter)
LABELS.update(shadow_wait="Wait 30 minutes from open", shadow_index="Positive Nifty 500",
              shadow_bid="60-second bid limit")

# Core controls are always tested. The analysts allocate additional replay slots.
CORE = ("baseline", "fresh", "sector", "fresh_sector", "volume", "time", "weak",
        "clock", "guard", "patient", "guard_patient", PAPER_RULE, *SHADOW)
QUESTIONS = tuple(k for k in RULES if k not in CORE)
# Each analyst test changes one aspect of the selected entry policy.
for _name in QUESTIONS:
    RULES[_name] = (*RULES[_name], "fresh")
    LABELS[_name] = LABELS[_name].replace("Checks +", "Fresh cross checks +")
MIN_REMAINING = timedelta(minutes=30)
WAIT = timedelta(seconds=60)


def time_fraction(session, now):
    end = exit_start(session)
    total = (end - session.opens).total_seconds()
    return max(0.0, min(1.0, (end - now).total_seconds() / total)) if total > 0 else 0.0


def reject(filters, setup, row, strength, remaining, *, market=None, quote=None, elapsed=None):
    if "weak" in filters and market["condition"] in ("weak", "stress"):
        return "Weak or stressed market blocks new entries"
    if "time" in filters and remaining < MIN_REMAINING:
        return "Under 30 minutes to scheduled exit"
    if "wait_open" in filters and (elapsed is None or elapsed < timedelta(minutes=30)):
        return "First 30 minutes of trading"
    if "positive_index" in filters and not market.get("move", 0) > 0:
        return "Nifty 500 is not above its prior close"
    if "spread" in filters and (quote.ask - quote.bid) * 10000 > 5 * quote.bid:
        return "Quoted spread exceeds 5 bps"
    if "breadth" in filters and market["breadth"] < 0.45:
        return "Fewer than 45% of stocks advancing"
    if "strength" in filters and row["close"] <= row["prior_close"]:
        return "Five-minute price not rising"
    if "hold" in filters and quote.bid <= trigger(row, setup):
        return "Bid no longer above signal trigger"
    if setup == "breakout":
        if "fresh" in filters and row["prior_close"] > row["high"]:
            return "Prior close already above opening high"
        if "sector" in filters and strength["sector"] <= 0:
            return "Sector return not positive"
        if "volume" in filters and row["relative"] < 2:
            return "Volume below twice the same-time average"
    return None


def trigger(row, setup):
    return max(row["vwap"], row["high"] if setup == "breakout" else row["prior_high"])


def objective(gross, filters, fraction, *, fitted=False):
    # A conservative volatility-time heuristic, not a learned probability.
    # A fitted model already sees remaining time. Never discount loss forecasts.
    if "clock" in filters and not fitted and gross > 0:
        return gross * sqrt(fraction)
    return gross


def entry_deadline(session, now, cutoff, filters):
    end = exit_start(session)
    if "time" in filters:
        end -= MIN_REMAINING
    if "patient" in filters:
        end = min(end, now + WAIT)
    return min(cutoff + timedelta(minutes=5), end)


def patient_limit(quote, tick, limit):
    # Buy only after the future ask plus impact crosses the posted bid.
    # No assumption that a touch, a last trade or queue priority gives a fill.
    return min(limit, paise(quote.bid) // tick * tick)
