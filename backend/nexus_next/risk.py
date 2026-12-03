from .domain import paise


def mark(book, quotes, now):
    fresh = True
    for key, pos in book["positions"].items():
        q = quotes.get(key)
        if q is None or not q.fresh(now):
            fresh = False
            continue
        pos["mark"] = paise(q.last)
        book["quote_times"][key] = q.at.isoformat()
    book["equity"] = (
        book["cash"]
        + sum(p["qty"] * p["mark"] for p in book["positions"].values())
        + sum(r["value"] for r in book.get("receivables", []))
    )
    if fresh:
        book["peak"] = max(book["peak"], book["equity"])
        if book["equity"] <= 0.85 * book["peak"]:
            book["risk"] = "reduce_only"
        elif book["risk"] == "normal" and book["equity"] <= 0.98 * book["prior_equity"]:
            book["risk"] = "daily_halt"
    return fresh


def scale(book):
    return 0.5 if book["equity"] <= 0.90 * book["peak"] else 1.0


def allowed_buy(book):
    return book["control"] == "normal" and book["risk"] == "normal"


def buy_room(book, key, sector):
    equity = book["equity"]
    positions = book["positions"]
    gross = sum(p["qty"] * p["mark"] for p in positions.values())
    issuer = positions.get(key, {})
    name_value = issuer.get("qty", 0) * issuer.get("mark", 0)
    sector_value = sum(
        p["qty"] * p["mark"] for p in positions.values() if p["sector"] == sector
    )
    return max(
        0,
        int(
            min(
                book["cash"],
                0.95 * scale(book) * equity - gross,
                0.05 * equity - name_value,
                0.25 * equity - sector_value,
            )
        ),
    )
