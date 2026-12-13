from datetime import date, datetime
from fractions import Fraction
import math
import re

from ..domain import Bar


def parse_day(value):
    for pattern in ("%d %b %Y", "%Y-%m-%d", "%d %B %Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(str(value).strip(), pattern).date()
        except ValueError:
            pass
    raise ValueError("Unrecognized corporate action date")


def actions(items, first, last):
    result = []
    for item in items:
        fields = {
            x["name"].lower().strip(): str(x["value"])
            for x in (item.get("event_details") or [])
            if x.get("value") is not None
        }
        top_date = item.get("expiry_date")
        detail_date = next(
            (v for k, v in fields.items() if k.startswith("ex") and "date" in k), None
        )
        if top_date and detail_date and parse_day(top_date) != parse_day(detail_date):
            raise ValueError("Conflicting ex-dates")
        ex_value = detail_date or top_date
        if not ex_value:
            if fields.get("record date") and parse_day(fields["record date"]) < first:
                continue
            raise ValueError("Unresolved ex-date")
        ex = parse_day(ex_value)
        if not first <= ex <= last:
            continue
        kind = item["name"].strip().lower()
        row = {"day": str(ex), "kind": kind}
        if kind == "dividend":
            amount = fields.get("amount", item.get("amount"))
            if amount is None:
                raise ValueError("Missing distribution amount")
            row["amount"] = float(amount)
            if not math.isfinite(row["amount"]) or row["amount"] < 0:
                raise ValueError("Invalid cash distribution")
            if fields.get("payment date"):
                row["payment"] = str(parse_day(fields["payment date"]))
        elif kind in {"split", "bonus"}:
            ratio = fields.get(
                "bonus ratio" if kind == "bonus" else "split ratio",
                fields.get("ratio") or item.get("ratio") or "",
            )
            match = re.fullmatch(r"\s*(\d+)\s*[:/]\s*(\d+)\s*", ratio)
            if not match:
                raise ValueError("Unverified split or bonus ratio")
            a, b = map(int, match.groups())
            if not a or not b:
                raise ValueError("Invalid share ratio")
            factor = Fraction(a, b)
            if kind == "bonus":
                factor += 1
            if factor <= 0:
                raise ValueError("Invalid share ratio")
            row["numerator"], row["denominator"] = factor.numerator, factor.denominator
        else:
            raise ValueError(f"Unresolved corporate action: {kind}")
        result.append(row)
    return sorted(result, key=lambda r: r["day"])


def adjusted_bars(candles, items, prior: date, basis: str):
    raw = sorted(
        [
            (date.fromisoformat(r[0][:10]), float(r[4]), int(r[5]), float(r[1]) if r[1] else None)
            for r in candles
            if date.fromisoformat(r[0][:10]) <= prior
        ],
        key=lambda r: r[0],
    )
    if not raw:
        return []
    history = actions(items, raw[0][0], prior)
    by_day = {}
    for action in history:
        by_day.setdefault(action["day"], []).append(action)
    factor = 1.0
    result = []
    for i in range(len(raw) - 1, -1, -1):
        day, close, volume, opening = raw[i]
        result.append(Bar(day=day, volume=volume, close=close, adjusted=close * factor, open=opening))
        for a in by_day.get(str(day), []):
            if basis == "total_return" or i == 0:
                continue
            if a["kind"] == "dividend":
                if basis not in {"raw", "split_adjusted"}:
                    raise ValueError("Dividend adjustment basis needs verification")
                factor *= 1 - a["amount"] / raw[i - 1][1]
            elif basis == "raw":
                factor *= a["denominator"] / a["numerator"]
            elif basis != "split_adjusted":
                raise ValueError("Split adjustment basis needs verification")
    return list(reversed(result))
