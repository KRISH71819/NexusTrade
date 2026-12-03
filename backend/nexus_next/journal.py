from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from . import ENGINE
from .domain import utcstamp


@dataclass(frozen=True)
class Event:
    kind: str
    at: str
    data: dict

    @classmethod
    def make(cls, kind: str, now: datetime, **data):
        return cls(kind, utcstamp(now), data)


def new_book(capital: int, cadence: str) -> dict:
    if capital <= 0 or cadence not in {"monthly", "weekly"}:
        raise ValueError("Invalid opening book")
    return {
        "engine": ENGINE,
        "cadence": cadence,
        "initial": capital,
        "cash": capital,
        "positions": {},
        "orders": {},
        "fees": 0,
        "turnover": 0,
        "peak": capital,
        "prior_equity": capital,
        "equity": capital,
        "risk": "normal",
        "control": "normal",
        "last_session": "",
        "review": "",
        "formed": False,
        "reviews": 0,
        "forward_reviews": 0,
        "snapshot": "",
        "last_bucket": "",
        "status": "awaiting_data",
        "reason": "Waiting for market inputs",
        "last_close": "",
        "valid_sessions": 0,
        "daily_turnover": 0,
        "reduced": {},
        "ranks": [],
        "quote_times": {},
        "benchmark_close": None,
        "source": "",
    }
