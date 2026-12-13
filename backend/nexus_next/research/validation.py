"""Identical dates, matched comparison returns and preregistered promotion tests."""

from datetime import date
from math import prod
from statistics import mean

from .backtest import REFERENCES
from .evaluate import metrics, paired_excess

MINIMUM_HISTORY = 120
MINIMUM_FORWARD = 60


def net(rows, days, stress=False):
    return 100 * (prod((rows[d]["equity"] - (rows[d]["cost_stress_paise"] if stress else 0))
                       / rows[d]["opening_equity"] for d in days) - 1)


def statistics(rows, days, declines):
    levels = [1.0]
    for d in days:
        levels.append(levels[-1] * rows[d]["equity"] / rows[d]["opening_equity"])
    stats = metrics(levels)
    if days:
        stats["max_drawdown_pct"] = max(stats["max_drawdown_pct"],
                                         100 * max(rows[d].get("drawdown", 0.0) for d in days))
    halted = [d for d in days if rows[d].get("halted")]
    return {
        **stats, "double_cost_pct": net(rows, days, True) if days else None,
        "declining_pct": net(rows, declines) if declines else None,
        "mean_exposure_pct": 100 * mean(rows[d]["exposure"] for d in days) if days else None,
        "halted_sessions": len(halted),
        **{k: sum(rows[d].get(k, 0) for d in days) for k in (
            "turnover", "session_fees_paise", "failed_exits", "missed_orders", "fills", "orders", "overnights")},
    }


def curve(rows, days):
    levels = {"0000-00-00": 1.0}
    previous = 1.0
    for day in days:
        previous *= rows[day]["equity"] / rows[day]["opening_equity"]
        levels[day] = previous
    return levels


def matched_fund(rows, index, days, capital):
    """A static direct-plan NAV comparison scaled to measured average gross exposure.

    This is retrospective attribution. It never supplies an intraday trading signal.
    The NAV already reflects ongoing fund expenses. Cash earns zero.
    """
    weight = mean(rows[d]["exposure"] for d in days)
    invested = int(capital * weight)
    if invested < 50_000:  # scheme minimum is 500 rupees
        invested = 0
    growth = prod(index[d]["fund"] / index[d]["fund_prior"] for d in days)
    held_days = (date.fromisoformat(days[-1]) - date.fromisoformat(index[days[0]]["prior"])).days
    early = 0.01 if held_days <= 15 else 0
    proceeds = invested * (1 - 0.00005) * growth * (1 - early) * (1 - 0.00001)
    return {"exposure_pct": 100 * invested / capital, "full_nav_pct": 100 * (growth - 1),
            "return_pct": 100 * (proceeds - invested) / capital, "early_load": early,
            "below_minimum": invested == 0 and weight > 0}


def compare(results, index, capital, *, forward=False):
    required = ("candidate", "breakout_v1", "monthly") if forward else ("candidate", *REFERENCES)
    # A separately evaluated ridge or overnight extension must also have
    # a fully observed rules-only or intraday control on the same dates.
    required += tuple(k for k in ("intraday", "rules") if k in results)
    wanted = sorted(index)
    days = [d for d in wanted if all(results.get(k, {}).get(d, {}).get("observed") for k in required)]
    missing = sorted(set(wanted) - set(days))
    actual = results.get("candidate", {})
    declines = [d for d in days if index[d]["tri"] < index[d]["tri_prior"]]
    primary = ("breakout_v1", "monthly")
    minimum = MINIMUM_FORWARD if forward else MINIMUM_HISTORY
    stats = {k: statistics(series, days, declines) for k, series in results.items() if all(d in series for d in days)}
    changed = sum(actual[d]["decisions"] != results["breakout_v1"][d]["decisions"] for d in days)
    complete = (len(days) >= minimum and not missing and bool(declines)
                and (not forward or changed >= 20))
    result = {
        "matched": len(days), "required": minimum, "changed": changed, "unmatched": missing,
        "declining": len(declines), "complete": complete, "passed": False,
        "start": days[0] if days else None, "end": days[-1] if days else None,
        "status": "inconclusive", "metrics": stats, "checks": {"matched_sessions": len(days) >= minimum},
    }
    if not days:
        return result
    confidence = paired_excess(curve(actual, days), curve(results["breakout_v1"], days),
                               block=5, samples=5000)
    tri_return = 100 * (prod(index[d]["tri"] / index[d]["tri_prior"] for d in days) - 1)
    candidate = stats["candidate"]
    middle = len(days) // 2
    dd = candidate["max_drawdown_pct"]
    halves = {k: [net(results[k], days[:middle]), net(results[k], days[middle:])]
              for k in ("candidate", *primary)}
    checks = {
        "matched_sessions": len(days) >= minimum and not missing,
        "positive_net": candidate["return_pct"] > 0,
        "primary_returns": all(candidate["return_pct"] > stats[k]["return_pct"] for k in primary),
        "both_halves": bool(middle) and all(halves["candidate"][i] > halves[k][i] for k in primary for i in (0, 1)),
        "drawdown": dd < 5 and all(dd <= stats[k]["max_drawdown_pct"] for k in primary),
        "down_market": bool(declines) and all(candidate["declining_pct"] > stats[k]["declining_pct"]
                                                for k in primary),
        "double_costs": candidate["double_cost_pct"] > 0,
        "benchmark": candidate["return_pct"] > tri_return,
        "confidence": confidence.get("interval_95", [0])[0] > 0,
        "execution": candidate["failed_exits"] == 0 and candidate["fills"] > 0,
        "comparisons": all(k in stats for k in required),
    }
    if forward:
        checks["changed_decisions"] = changed >= 20
    missed = [d for d in days if (actual[d].get("halted") or actual[d].get("restricted"))
              and index[d]["tri"] > index[d]["tri_prior"] and results["breakout_v1"][d]["equity"]
              / results["breakout_v1"][d]["opening_equity"] > actual[d]["equity"] / actual[d]["opening_equity"]]
    result.update(checks=checks, halves=halves, confidence=confidence, tri_pct=tri_return,
                  fund=matched_fund(actual, index, days, capital), possible_missed_recoveries=len(missed))
    if complete:
        result["passed"] = all(checks.values())
        result["status"] = "passed" if result["passed"] else "failed"
    return result
