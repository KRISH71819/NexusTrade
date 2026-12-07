"""Point-in-time NSE quarterly results and the official Nifty 500 TRI."""

import asyncio
from datetime import date, datetime, timedelta
from hashlib import sha256
import json
import math
from xml.etree import ElementTree

import httpx

from ..domain import IST
from .swing_context import (
    EXCHANGE_HOSTS, bounded_download, effective_time, listed_members, save_context,
)

RESULTS = "https://www.nseindia.com/api/integrated-filing-results"
TRI = "https://www.niftyindices.com/BackPage/getTotalReturnIndexString"
NSE_HEADERS = {
    "User-Agent": "Mozilla/5.0",
    "Accept": "application/json",
    "Referer": "https://www.nseindia.com/companies-listing/corporate-integrated-filing",
}


def quarterly_facts(content, member, row, published, seen):
    root = ElementTree.fromstring(content)
    period = datetime.strptime(row["qe_Date"], "%d-%b-%Y").date()
    ns = {"x": "http://www.xbrl.org/2003/instance"}
    facts = {}
    for element in root:
        context = element.get("contextRef")
        if context and element.text and element.text.strip():
            facts.setdefault(context, {})[element.tag.rsplit("}", 1)[-1]] = (
                element.text.strip(), element.get("unitRef")
            )
    for ctx in root.findall("x:context", ns):
        if ctx.find("x:entity/x:segment", ns) is not None or ctx.find("x:scenario", ns) is not None:
            continue
        start = ctx.findtext("x:period/x:startDate", namespaces=ns)
        end = ctx.findtext("x:period/x:endDate", namespaces=ns)
        if not start or end != str(period) or not 75 <= (period - date.fromisoformat(start)).days <= 100:
            continue
        values = facts.get(ctx.get("id"), {})
        if values.get("ISIN", ("",))[0] != member["isin"]:
            continue
        scope = values.get("NatureOfReportStandaloneConsolidated", ("",))[0]
        if scope.casefold() != row["consolidated"].casefold():
            continue
        sales = "RevenueFromOperations" if "RevenueFromOperations" in values else "Income"
        revenue, profit = (values.get(key) for key in (sales, "ProfitLossForPeriod"))
        if not revenue or not profit or revenue[1] != "INR" or profit[1] != "INR":
            continue
        r, p = float(revenue[0]), float(profit[0])
        if not math.isfinite(r) or r <= 0 or not math.isfinite(p):
            continue
        return {
            "id": str(row["seq_Id"]), "instrument": member["key"], "scope": scope,
            "period": str(period), "start": start, "revenue": r, "profit": p, "revenue_field": sales,
            "published": published.isoformat(), "first_seen": seen.isoformat(),
            "verified_at": seen.isoformat(), "url": row["xbrl"],
            "sha256": sha256(content).hexdigest(),
        }
    raise ValueError("No comparable INR quarter in the document")


def summarize_quarters(records):
    grouped = {}
    for record in sorted(records, key=lambda entry: entry["published"]):
        grouped.setdefault(record["scope"], {})[record["period"]] = record
    summaries = []
    for records_by_day in grouped.values():
        quarters = sorted(records_by_day.values(), key=lambda row: row["period"], reverse=True)
        newest = quarters[0]
        period = date.fromisoformat(newest["period"])
        comparable = [
            row for row in quarters[1:] if row["revenue_field"] == newest["revenue_field"]
            and 360 <= (period - date.fromisoformat(row["period"])).days <= 370
        ]
        if not comparable or comparable[0]["profit"] == 0:
            continue
        previous = comparable[0]
        last_four = quarters[:4]
        consecutive = len(last_four) == 4 and all(
            75 <= (date.fromisoformat(a["period"]) - date.fromisoformat(b["period"])).days <= 105
            and b["revenue_field"] == newest["revenue_field"]
            for a, b in zip(last_four, last_four[1:])
        )
        sources = [newest, previous, *(last_four[1:] if consecutive else [])]
        summaries.append({
            **newest,
            "first_seen": max(row["first_seen"] for row in sources),
            "verified_at": max(row["verified_at"] for row in sources),
            "published": max(row["published"] for row in sources),
            "comparison_url": previous["url"],
            "revenue_growth": newest["revenue"] / previous["revenue"] - 1,
            "profit_growth": (newest["profit"] - previous["profit"]) / abs(previous["profit"]),
            "ttm_revenue": sum(row["revenue"] for row in last_four) if consecutive else None,
        })
    return max(summaries, key=lambda row: (row["period"], row["scope"] == "Consolidated"),
               default=None)


async def issuer_results(http, store, member, now):
    params = {
        "index": "equities", "type": "Integrated Filing- Financials",
        "symbol": member["symbol"],
    }
    try:
        res = await http.get(RESULTS, params=params, headers=NSE_HEADERS, timeout=10)
        res.raise_for_status()
    except httpx.HTTPError:
        res = await http.get(
            RESULTS.replace(".com", ".in"), params=params, headers=NSE_HEADERS, timeout=10,
        )
        res.raise_for_status()
    candidates = {}
    for row in res.json()["data"]:
        if row.get("symbol") != member["symbol"] or not (row.get("xbrl") or "").endswith(".xml"):
            continue
        published = effective_time(row.get("revised_Date") or row.get("broadcast_Date")
                                   or row.get("creation_Date"))
        if published > now:
            continue
        key = (row["qe_Date"].upper(), row["consolidated"])
        if key not in candidates or candidates[key][1] < published:
            candidates[key] = row, published
    records = []
    for scope in ("Consolidated", "Standalone"):
        pairs = sorted(
            (pair for pair in candidates.values() if pair[0]["consolidated"] == scope),
            key=lambda pair: datetime.strptime(pair[0]["qe_Date"], "%d-%b-%Y"), reverse=True,
        )
        for row, published in pairs[:7]:
            key = "nse-facts/" + member["isin"] + "/" + str(row["seq_Id"])
            saved = await asyncio.to_thread(store.get, key)
            if saved is None:
                try:
                    data = await bounded_download(http, row["xbrl"], EXCHANGE_HOSTS)
                    saved = await asyncio.to_thread(quarterly_facts, data, member, row, published, datetime.now(IST))
                except (ValueError, ElementTree.ParseError):
                    saved = {"incomparable": True}
                await asyncio.to_thread(store.put, key, saved)
            if not saved.get("incomparable"):
                records.append(saved)
        summary = summarize_quarters(records)
        if summary:
            await asyncio.to_thread(
                store.put,
                f"nse-quarter-summary/{member['isin']}/{summary['id']}/{summary['verified_at']}",
                summary,
            )
            return summary
    return None


async def refresh_fundamentals(http, store, session):
    members = await asyncio.to_thread(listed_members, store, session.day)
    if not members:
        return
    now = datetime.now(IST)
    _, before = await asyncio.to_thread(store.read, "swing-context")
    before = before or {}
    checks = before.get("fundamental_checks", {})
    selected = sorted(members.values(), key=lambda m: (checks.get(m["key"], ""), m["symbol"]))[:24]
    semaphore = asyncio.Semaphore(4)

    async def one(member):
        async with semaphore:
            try:
                return member["key"], await issuer_results(http, store, member, now), True
            except (httpx.HTTPError, ValueError, KeyError, TypeError, ElementTree.ParseError):
                return member["key"], None, False

    outcomes = await asyncio.gather(*(one(member) for member in selected))

    def apply(state):
        retained = {
            (row["instrument"], row["period"], row["verified_at"]): row
            for row in state.get("fundamentals", [])
            if 0 <= (session.day - date.fromisoformat(row["period"])).days <= 185
        }
        last_checks = state.get("fundamental_checks", {}).copy()
        for key, result, _ in outcomes:
            last_checks[key] = now.isoformat()
            if result:
                retained[(key, result["period"], result["verified_at"])] = result
        state.update(
            fundamentals=list(retained.values()), fundamental_checks=last_checks,
            coverage={**state.get("coverage", {}),
                      "fundamentals": len({key for key, _, _ in retained if key in
                                           {m["key"] for m in members.values()}}),
                      "fundamental_errors": sum(not ok for _, _, ok in outcomes)},
        )
    await asyncio.to_thread(save_context, store, apply)


async def refresh_tri(http, store, day, prior):
    required = [f"nifty500-tri/{when}" for when in (day, prior)]
    saved = await asyncio.to_thread(store.get_many, required)
    if all(saved.get(key) for key in required):
        return
    # Request recent history to retry delayed and previously missed closes.
    start = day - timedelta(days=110)
    query = ("{'name':'NIFTY 500','startDate':'"
             + start.strftime("%d-%b-%Y") + "','endDate':'" + day.strftime("%d-%b-%Y")
             + "','indexName':'Nifty 500'}")
    result = await http.post(
        TRI, json={"cinfo": query}, timeout=15, headers={
            "User-Agent": "Mozilla/5.0",
            "Referer": "https://www.niftyindices.com/reports/historical-data",
        },
    )
    result.raise_for_status()
    rows = result.json()
    if isinstance(rows, dict) and "d" in rows:
        rows = rows["d"]
    if isinstance(rows, str):
        rows = json.loads(rows)
    if not isinstance(rows, list):
        raise ValueError("Invalid official total-return response")
    def save():
        values = {}
        for row in rows:
            if row["Index Name"].strip().upper() != "NIFTY 500":
                continue
            when = datetime.strptime(row["Date"].strip(), "%d %b %Y").date()
            value = float(str(row["TotalReturnsIndex"]).replace(",", ""))
            if start <= when <= day and value > 0 and math.isfinite(value):
                values[f"nifty500-tri/{when}"] = {"value": value, "source": TRI}
        known = store.get_many(values)
        for key, value in values.items():
            if not known.get(key):
                store.put(key, value)
        if any(not store.get(key) for key in required):
            raise ValueError("Missing required finalized Nifty 500 TRI observations")

    await asyncio.to_thread(save)
