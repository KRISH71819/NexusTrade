from __future__ import annotations

import math
import random
from statistics import mean, stdev


def metrics(equity):
    if not equity or min(equity) <= 0:
        return {
            "sessions": 0,
            "return_pct": None,
            "max_drawdown_pct": None,
            "sharpe": None,
        }
    peak, dd = equity[0], 0.0
    for value in equity:
        peak = max(peak, value)
        dd = max(dd, 1 - value / peak)
    returns = [b / a - 1 for a, b in zip(equity, equity[1:])]
    sd = stdev(returns) if len(returns) > 1 else 0.0
    return {
        "sessions": len(returns),
        "return_pct": (equity[-1] / equity[0] - 1) * 100,
        "max_drawdown_pct": dd * 100,
        "sharpe": math.sqrt(252) * mean(returns) / sd if sd else None,
    }


def paired_excess(strategy, benchmark, block=5, samples=1000):
    days = sorted(set(strategy) & set(benchmark))
    if set(strategy) != set(benchmark) or len(days) < 2 * block + 1:
        return {"status": "insufficient_matched_sessions", "dates": len(days)}
    excess = [
        (strategy[b] / strategy[a] - benchmark[b] / benchmark[a])
        for a, b in zip(days, days[1:])
    ]
    rng = random.Random(20261202)
    estimates = []
    for _ in range(samples):
        sample = []
        while len(sample) < len(excess):
            first = rng.randrange(len(excess) - block + 1)
            sample.extend(excess[first : first + block])
        estimates.append(mean(sample[: len(excess)]))
    estimates.sort()
    return {
        "status": "evaluated",
        "dates": len(days),
        "mean_daily_excess": mean(excess),
        "interval_95": [
            estimates[int(samples * 0.025)],
            estimates[int(samples * 0.975)],
        ],
    }


def folds(months, train=36, select=6, test=6, holdout=12):
    ordered = sorted(set(months))
    for i in range(0, len(ordered) - holdout - train - select - test + 1, test):
        start = i + train
        end = start + select
        yield ordered[i:start], ordered[start:end], ordered[end : end + test]
