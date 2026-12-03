"""Evaluate dated private paper books against operator-supplied TRI and investable passive values."""

import argparse
import csv
from datetime import date
import json
import math
from pathlib import Path

from ..settings import Settings
from .evaluate import metrics, paired_excess


def compare(store, reference, monthly_infra=0.0, cost_multiplier=1.0):
    if (
        not math.isfinite(monthly_infra)
        or not math.isfinite(cost_multiplier)
        or monthly_infra < 0
        or cost_multiplier < 1
    ):
        raise ValueError(
            "Use nonnegative infrastructure cost and a cost multiplier of at least 1"
        )
    by_date = {date.fromisoformat(r["date"]).isoformat(): r for r in reference}
    if len(by_date) != len(reference):
        raise ValueError("Reference dates must be unique")
    result = {}
    for name in ("paper", "weekly"):
        _, book = store.read(name)
        closes = {r["day"]: r for r in reversed(store.events(name, "close", 10000))}
        recorded = {
            day: row
            for day, row in closes.items()
            if row["observed"] and row["equity"] > 0
        }
        forward_observations = {
            day: row for day, row in recorded.items() if row.get("forward_observed")
        }
        obs = forward_observations or recorded
        dates = sorted(obs.keys() & by_date.keys())
        gaps = sorted(obs.keys() - by_date.keys())
        first = date.fromisoformat(dates[0]) if dates else None
        net = {}
        for day in dates:
            elapsed = (date.fromisoformat(day) - first).days
            net[day] = (
                obs[day]["equity"]
                - (cost_multiplier - 1) * obs[day]["fees"]
                - monthly_infra * 100 * elapsed / 30.4375
            )
        row = {
            "observed": len(obs),
            "matched": len(dates),
            "matched_forward": len(dates) if forward_observations else 0,
            "observation_type": "forward"
            if forward_observations
            else "recorded_or_replayed",
            "incomplete": sorted(closes.keys() - recorded.keys()),
            "missing_reference": gaps,
            "total_fees_paise": book["fees"] if book else 0,
            "reviews": book["reviews"] if book else 0,
            "forward_reviews": book.get("forward_reviews", 0) if book else 0,
            "matched_period": metrics(list(net.values())),
        }
        fields = ["tri", "passive"]
        if dates and all(by_date[d].get("system_a") for d in dates):
            fields.append("system_a")
        if any(v <= 0 for v in net.values()):
            row["status"] = "capital_exhaustion_under_cost_assumptions"
            result[name] = row
            continue
        for field in fields:
            comparator = {d: float(by_date[d][field]) for d in dates}
            if any(not math.isfinite(v) or v <= 0 for v in comparator.values()):
                raise ValueError("Reference levels must be finite and positive")
            row[field] = paired_excess(net, comparator)
            if (
                field == "passive"
                and dates
                and all("invested" in obs[d] for d in dates)
            ):
                matched = {dates[0]: 1.0}
                for prev, day in zip(dates, dates[1:]):
                    exposure = min(1.0, obs[prev]["invested"] / obs[prev]["equity"])
                    change = comparator[day] / comparator[prev] - 1.0
                    matched[day] = matched[prev] * (1.0 + exposure * change)
                row["passive_exposure_matched"] = paired_excess(net, matched)
        row["status"] = (
            "insufficient_evidence"
            if gaps or row["matched_forward"] < 60 or row["forward_reviews"] < 3
            else "operator_review"
        )
        result[name] = row
    return {
        "monthly_infrastructure_inr": monthly_infra,
        "trading_cost_multiplier": cost_multiplier,
        **result,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "reference",
        type=Path,
        help="CSV with date,tri,passive and optional system_a columns",
    )
    parser.add_argument("--monthly-infrastructure-inr", type=float, default=0.0)
    parser.add_argument("--cost-multiplier", type=float, default=1.0)
    args = parser.parse_args()
    store = Settings.load().open_store()
    try:
        with args.reference.open(encoding="utf-8-sig", newline="") as f:
            result = compare(
                store,
                list(csv.DictReader(f)),
                args.monthly_infrastructure_inr,
                args.cost_multiplier,
            )
            print(json.dumps(result, indent=2))
    finally:
        store.close()
