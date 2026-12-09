"""Build a private, deterministic session record from a sealed paper close."""

from datetime import datetime

from ..domain import IST
from ..execution.costs import fees


def seal(store, name, day):
    key = f"session-audit/{name}/{day}"
    existing = store.get(key)
    if existing is not None:
        return existing

    def events(kind):
        return [
            row
            for row in store.events(name, kind, 1000)
            if datetime.fromisoformat(row["at"]).astimezone(IST).date() == day
        ]

    closes = events("close")
    if not closes:
        return None
    close = closes[0]
    orders = events("order")
    submitted = [row for row in orders if row["status"] == "submitted"]
    fills = events("fill")
    executed = {row["order_id"] for row in fills}
    complete = {row["order_id"] for row in fills if row["remaining"] == 0}
    reviews = events("review")
    disclosure_reductions = events("disclosure_reduction")
    opening = close.get("opening_equity")
    cash, invested = close.get("cash"), close.get("invested")
    net = close["equity"] - opening if close["observed"] and opening else None
    actual_fees = sum(sum(row["fees"].values()) for row in fills)
    planned_fees = sum(
        sum(fees(row["limit"] * row["qty"], row["side"] == "SELL").values())
        for row in submitted
    )
    record = {
        "day": str(day),
        "book": name,
        "engine": close.get("engine"),
        "strategy": close.get("strategy"),
        "observed": close["observed"],
        "forward_observed": close.get("forward_observed", False),
        "source": close.get("source"),
        "watermark": close["at"],
        "snapshot": close.get("snapshot"),
        "eligible": close.get("eligible"),
        "expected": close.get("expected"),
        "issues": close.get("issues", []),
        "position_count": close["positions"],
        "intended_exposure_pct": reviews[0].get("intended_exposure_pct")
        if reviews
        else None,
        "exposure_pct": round(100 * invested / max(1, close["equity"]), 3)
        if invested is not None
        else None,
        "submitted": len(submitted),
        "fill_events": len(fills),
        "filled_orders": len(complete),
        "partially_filled_orders": len(executed - complete),
        "unfilled_orders": sum(row["id"] not in executed for row in submitted),
        "cancelled": sum(row["status"] == "cancelled" for row in orders),
        "changed_decisions": len({key for review in reviews
                                  for key in review.get("decision", {}).get("policy_changes", [])}),
        "event_reductions": len(disclosure_reductions),
        "submitted_symbols": sorted({row["symbol"] for row in submitted}),
        "closing_risk": close.get("risk"),
        "risk_events": list(reversed(events("risk"))),
        "review_status": reviews[0]["status"] if reviews else close["status"],
        "review_reason": reviews[0]["reason"] if reviews else close.get("review_reason"),
        "review_timing": reviews[0].get("timing") if reviews else None,
        "planned_fees_paise": planned_fees,
        "fill_fees_paise": actual_fees,
        "planned_fees_pct": round(100 * planned_fees / opening, 4) if opening else None,
        "fill_fees_pct": round(100 * actual_fees / opening, 4) if opening else None,
        "net_pnl_paise": net,
        "gross_pnl_paise": net + actual_fees if net is not None else None,
        "net_return_pct": round(100 * net / opening, 3) if net is not None else None,
        "benchmark_status": "reference_total_return_pending",
        "cash_reconciled": cash + invested + close["receivables"] == close["equity"]
        if cash is not None and invested is not None and "receivables" in close
        else None,
    }
    store.put(key, record)
    return store.get(key)


def model_evidence(record):
    # Never share security identifiers, order prices, raw feeds or the account ledger.
    return {
        key: record.get(key)
        for key in (
            "observed",
            "strategy",
            "forward_observed",
            "eligible",
            "expected",
            "position_count",
            "intended_exposure_pct",
            "exposure_pct",
            "submitted",
            "fill_events",
            "filled_orders",
            "partially_filled_orders",
            "unfilled_orders",
            "cancelled",
            "changed_decisions",
            "event_reductions",
            "planned_fees_pct",
            "fill_fees_pct",
            "closing_risk",
            "review_status",
            "review_timing",
            "net_return_pct",
            "benchmark_status",
            "cash_reconciled",
        )
    }
