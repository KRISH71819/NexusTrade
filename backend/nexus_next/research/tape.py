"""Causal, integrity-checked iterators over private quote tapes and licensed extracts."""

from datetime import datetime, timedelta
from itertools import groupby
import json
from math import ceil, isfinite
from pathlib import Path
import re

from ..data.phases import phase
from ..data.recorder import Recorder, parts, read_events, stamp
from ..data.upstox import INDEX
from ..domain import IST, IntradayBar, Quote, Session, Snapshot
from ..policy import digest
from ..signals.breakout import FIVE, session_view

HEX = re.compile(r"^[a-f0-9]{64}$")
SOURCES = ("Upstox", "licensed-nse")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def as_time(value):
    at = datetime.fromisoformat(value)
    require(at.tzinfo is not None, "Missing information timezone")
    return at


def sessions(root):
    return sorted(p for p in Path(root).iterdir() if p.is_dir() and
                  re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", p.name))


def validate_inputs(value, session, at):
    snap = Snapshot.model_validate(value["snapshot"])
    prices, roster = value["prices"], value["roster"]
    require(snap.observed <= at and not snap.issues(session, at, set()), "Incomplete or future snapshot")
    require(snap.source in SOURCES and snap.expected >= 500, "Unknown data source or incomplete Nifty universe")
    require(HEX.fullmatch(roster["roster_sha256"]) and HEX.fullmatch(roster["instrument_sha256"]),
            "Dated roster evidence missing")
    known_at = as_time(roster["observed"])
    require(known_at <= snap.observed and known_at.astimezone(IST).date() <= session.day,
            "Future constituent list")
    members = {member["key"]: member for member in roster["members"]}
    require(len(members) == len(roster["members"]) == snap.expected
            and len({m["isin"] for m in members.values()}) == snap.expected and
            all(members.get(r.member.key) == r.member.model_dump(mode="json") for r in snap.rows),
            "Dated constituent identity mismatch")
    prior = str(session.prior)
    days = prices["days"]
    require(len(days) >= 253 and days[-1] == prior and days == sorted(set(days)),
            "Price inputs not aligned to the prior session")
    require(len(prices.get("index_returns", [])) == 60 and
            all(isfinite(r) and r > -1 for r in prices["index_returns"]), "Missing index volatility history")
    for candidate in snap.rows:
        row = prices["rows"][candidate.member.key]
        changes = row.get("returns_60", [])
        require(len(changes) == 60 and all(isfinite(r) and r > -1 for r in changes)
                and max(row.get("confirmations", {}), default=prior) <= prior,
                "Missing aligned 60-session history or future confirmation")
    for actions in value["actions"].values():
        for action in actions:
            require(action["day"] <= str(session.day) and action["kind"] in ("split", "bonus", "dividend"),
                    "Future or unresolved corporate action")
    return snap


def validate_official(data, session, instant):
    require(instant >= session.closes and data["day"] == str(session.day), "Invalid official closing time")
    require(all(data.get(k, 0) > 0 and isfinite(data[k]) for k in ("tri_prior", "tri", "fund_prior", "fund")),
            "Missing official benchmarks")
    require(HEX.fullmatch(data["evidence"]["cash_sha256"]) and
            HEX.fullmatch(data["evidence"]["index_sha256"]), "Missing official file digests")
    require(data["closes"] and all(v > 0 and isfinite(v) for v in data["closes"].values()),
            "Invalid official marks")


def coverage(directory, *, intraday_only=False):
    """Fast preflight. Full causal validation runs again during execution."""
    import duckdb

    directory = Path(directory)
    files = parts(directory)
    paths = [str(p) for p in files]
    result = {"day": directory.name, "parts": len(files), "data": digest([p.name for p in files]),
              "bytes": sum(p.stat().st_size for p in files), "qualified": False, "issues": []}
    with duckdb.connect(config={"threads": 2, "memory_limit": "768MB"}) as db:
        rows = db.execute("""SELECT received, kind, detail FROM read_parquet(?)
                             WHERE kind in ('session','inputs','official','session_end','license','loss')
                             ORDER BY received, "sequence" """, [paths]).fetchall()
        session, snap, official, ended, licensed = None, None, None, False, False
        for clock, kind, detail in rows:
            item, now = json.loads(detail), as_time(stamp(clock))
            if kind == "session":
                latest = Session.model_validate(item)
                require(str(latest.day) == directory.name and session in (None, latest), "Session mismatch")
                session = latest
            elif kind == "inputs":
                require(session, "Missing session before snapshot")
                late = not snap and now > session.review_opens
                snap = validate_inputs(item, session, now)
                if late:
                    result["issues"].append("Late snapshot")
            elif kind == "loss":
                result["issues"].append("Dropped observations")
            elif kind == "license":
                licensed = bool(item.get("provider") and item.get("license_id") and
                                item.get("data_sha256") and item.get("personal_research"))
            elif kind == "official":
                require(session, "Missing session before final prices")
                validate_official(item, session, now)
                official = item
            elif kind == "session_end":
                require(session and now >= session.closes and item.get("day") == directory.name,
                        "Premature recording end")
                if item.get("dropped") != 0:
                    result["issues"].append("Dropped observations")
                ended = True
        require(session and snap and (official or intraday_only) and ended,
                "Session, inputs, official prices or end marker missing")
        require(snap.source != "licensed-nse" or licensed, "Archive license provenance missing")
        start, end = (round(t.timestamp() * 1e6) for t in (session.opens, session.closes))
        stats = db.execute("""
          SELECT count(*) FILTER (WHERE kind='quote'), count(*) FILTER (WHERE kind='minute'),
                 count(*) FILTER (WHERE kind='index'), count(*) FILTER (WHERE kind='decision'),
                 count(*) FILTER (WHERE kind='quote' AND (exchange > received OR
                  bid<=0 OR ask<bid OR ask_size<0 OR bid_size<0 OR exchange IS NULL)),
                 count(*) FILTER (WHERE kind='minute' AND exchange + 60000000 > received)
          FROM read_parquet(?) WHERE received >= ? AND received < ?""", [paths, start, end]).fetchone()
        result.update(quotes=stats[0], minutes=stats[1], indices=stats[2], decisions=stats[3],
                      prior=str(session.prior), eligible=len(snap.rows), source=snap.source,
                      **{k: official[k] for k in ("tri", "tri_prior", "fund", "fund_prior") if official})
        if stats[1] < len(snap.rows) * 15 or not stats[2] or not stats[3]:
            result["issues"].append("Missing opening candles, index or decision times")
        if stats[4] or stats[5]:
            result["issues"].append("Malformed or future observations")
        # One liquid observation somewhere in a session is insufficient. Require
        # actionable depth and index observations throughout the full entry window.
        buckets = db.execute("""
          SELECT (received - ?) // 300000000 AS bucket,
            count(DISTINCT instrument) FILTER (WHERE kind='quote' AND phase='continuous'
              AND received-exchange BETWEEN 0 AND 20000000 AND ask_size>0 AND bid_size>0
              AND lower>0 AND upper>lower AND instrument IN (SELECT unnest(?))),
            count(*) FILTER (WHERE kind='index' AND instrument=? AND received-exchange BETWEEN 0 AND 20000000)
          FROM read_parquet(?) WHERE received BETWEEN ? AND ? GROUP BY 1""",
          [start, [r.member.key for r in snap.rows], INDEX, paths, start, end - 1]).fetchall()
        target = max(0, (end - start) // 300000000 - 6)
        good = sum(0 <= bucket < target and n >= ceil(len(snap.rows) * 0.90) and index > 0
                   for bucket, n, index in buckets)
        result.update(quote_windows=good, expected_windows=target)
        if not target or good < ceil(target * 0.95):
            result["issues"].append("Insufficient dated depth or index coverage")
        gap = db.execute("""
            SELECT min(received), max(received), max(distance) FROM (
              SELECT received, received - lag(received) OVER (ORDER BY received) AS distance
              FROM read_parquet(?) WHERE kind='decision' AND received>=? AND received<?)
        """, [paths, start, end]).fetchone()
        if not gap[2] or max(gap[0] - start, end - gap[1], gap[2]) > 60_000_000:
            result["issues"].append("Decision clock gap above one minute")
    if intraday_only:
        # A diagnostic, even one with complete quotes, must never qualify an
        # independent research session or substitute a price for missing NAV.
        result["diagnostic_ready"] = not result["issues"]
    else:
        result["qualified"] = not result["issues"]
    return result


def frames(directory, *, watch=None, diagnostic_close=None):
    """Stream snapshots as they were known. Mutable quote maps are consumed synchronously."""
    session = snap = official = None
    prices, actions, profiles, context, calendar = {}, {}, {}, {}, {}
    quotes, index, bars = {}, {}, {}
    changed = set()
    prior_decision = None
    auction = None
    previous_cutoff, cache = None, {}
    ended = False
    # Production merges all updates from a feed packet before looking for
    # stops. Replaying the first stock ahead of its accompanying index could
    # spuriously reject a valid order or mark only part of a portfolio.
    for receipt, packet in groupby(read_events(directory), lambda r: r["received"]):
        now = as_time(stamp(receipt))
        urgent = set()
        for row in packet:
            kind, key = row["kind"], row["instrument"]
            if kind == "quote":
                require(session and row["exchange"] <= row["received"], "Future or undated quote")
                previous = quotes.get(key)
                if previous and row["exchange"] <= round(previous.at.timestamp() * 1e6):
                    continue
                if row["phase"] != "continuous":
                    continue
                instant = as_time(stamp(row["exchange"]))
                require(phase(session, instant, key, auction) == "continuous", "Quote during auction")
                quote = Quote(at=instant, **{k: row[k] for k in (
                    "last", "bid", "ask", "bid_size", "ask_size", "lower", "upper")})
                quotes[key] = quote
                changed.add(key)
                if watch and snap and prior_decision and now > prior_decision and watch(key, quote, now):
                    urgent.add(key)
            elif kind == "minute":
                bar = IntradayBar.model_validate_json(row["detail"])
                require(session and session.opens <= bar.at < session.closes and
                        bar.at + timedelta(minutes=1) <= now and not bar.at.second and not bar.at.microsecond
                        and row["exchange"] == round(bar.at.timestamp() * 1e6), "Future or misaligned minute")
                if phase(session, bar.at, key, auction) == "continuous":
                    bars.setdefault(key, {})[bar.at] = bar
            elif kind == "index":
                instant = as_time(stamp(row["exchange"]))
                require(instant <= now and row["last"] > 0, "Future or invalid index")
                if key not in index or instant > index[key][0]:
                    index[key] = (instant, row["last"])
            elif kind == "decision":
                if not session or not snap or now < session.opens or now >= session.closes:
                    continue
                require(not prior_decision or now > prior_decision, "Duplicate decision or clock reversal")
                prior_decision = now
                cutoff = (now - session.opens) // FIVE
                # Refresh incomplete opening minutes through the same grace window as production.
                elapsed = (now - session.opens) % FIVE
                if previous_cutoff != cutoff or elapsed.total_seconds() < 45:
                    cache = session_view(session, now, bars, profiles, prices, index, None, calendar)
                    previous_cutoff = cutoff
                data = {**cache, "calendar": calendar}
                if INDEX in index:
                    instant, price = index[INDEX]
                    data.update(index_at=instant, index=price if now - instant <= timedelta(seconds=20) else None)
                yield {"session": session, "snapshot": snap, "data": data, "quotes": quotes,
                       "changed": changed, "now": now, "prices": prices, "context": context,
                       "actions": actions, "auction": auction}
                changed = set()
            else:
                detail = json.loads(row["detail"]) if row["detail"] else {}
                if kind == "session":
                    new = Session.model_validate(detail)
                    require(session in (None, new) and str(new.day) == Path(directory).name, "Wrong tape session")
                    session = new
                elif kind == "inputs":
                    snap = validate_inputs(detail, session, now)
                    actions, prices = detail["actions"], detail["prices"]
                    auction = set(detail["roster"].get("auction_keys") or ()) or None
                elif kind == "profile":
                    profile = detail["profile"]
                    dates = profile.get("days", [])
                    require(len(dates) <= 20 and dates == sorted(set(dates)) and
                            all(d <= str(session.prior) for d in dates)
                            and (not profile.get("volume") or len(dates) == 20), "Future volume baseline")
                    profiles[detail["key"]] = profile
                elif kind == "calendar":
                    require(not detail.get("at") or as_time(detail["at"]) <= now, "Future earnings calendar")
                    calendar = detail
                elif kind == "context":
                    require(not detail.get("last_poll") or as_time(detail["last_poll"]) <= now,
                            "Disclosure poll from the future")
                    context = detail
                elif kind == "loss":
                    raise ValueError("Dropped market data")
                elif kind == "session_end":
                    require(session and now >= session.closes and detail.get("dropped") == 0 and
                            detail.get("day") == str(session.day), "Invalid recording end")
                    ended = True
                elif kind == "official":
                    validate_official(detail, session, now)
                    official = detail
        if urgent and now != prior_decision and session.opens <= now < session.closes:
            data = {**cache, "calendar": calendar}
            if INDEX in index:
                instant, price = index[INDEX]
                data.update(index_at=instant, index=price if now - instant <= timedelta(seconds=20) else None)
            yield {"session": session, "snapshot": snap, "quotes": quotes, "urgent": urgent,
                   "changed": set(urgent), "now": now, "prices": prices, "context": context,
                   "actions": actions, "auction": auction, "data": data}
    if diagnostic_close is not None:
        # Entry diagnostics can use reconciled exchange prices before the fund
        # NAV arrives. These marks never qualify a historical comparison.
        require(diagnostic_close["day"] == str(session.day) and diagnostic_close["closes"],
                "Invalid diagnostic price date")
        official = diagnostic_close
    require(prior_decision and official and ended, "Incomplete recording")
    yield {"session": session, "snapshot": snap, "quotes": quotes, "official": official,
           "prices": prices, "actions": actions, "context": context, "auction": auction,
           "data": {}, "now": session.closes + timedelta(minutes=60)}


def inventory(root):
    reports = []
    for directory in sessions(root):
        try:
            reports.append(coverage(directory))
        except (KeyError, ValueError, TypeError, OSError, IndexError) as exc:
            reports.append({"day": directory.name, "qualified": False,
                            "issues": [str(exc)[:120] if isinstance(exc, ValueError) else type(exc).__name__]})
    return reports

def import_archive(source, root, *, fees_inr=None, budget_inr=None):
    """Import normalized exchange messages one day at a time, preserving exact receipt order."""
    from hashlib import sha256
    from ..data.recorder import micros

    source, root = Path(source), Path(root)
    require(all(n is None or isfinite(n) and n >= 0 for n in (fees_inr, budget_inr)),
            "Invalid archive cost or budget")
    sha = sha256()
    with source.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1_048_576), b""):
            sha.update(chunk)
    recorder = Recorder(root)
    recorder.prepare()
    previous = None
    count = 0
    with source.open(encoding="utf-8-sig") as stream:
        header = json.loads(next(stream))
        session = Session.model_validate(header["session"])
        require(not (root / str(session.day)).exists(), "Import into a new directory. Do not mix sources")
        require(header["source"] == "licensed-nse" and header.get("provider") and
                header.get("license_id") and header.get("personal_research") is True, "Archive entitlement missing")
        start = as_time(header["at"])
        require(start <= session.opens, "Missing opening sequence")
        recorder.begin(session, set(header.get("auction_keys", ())) or None)
        recorder.note(start, "session", session.model_dump(mode="json"))
        recorder.note(start, "license", {"provider": header["provider"], "personal_research": True,
                                        "license_id": digest(header["license_id"]), "data_sha256": sha.hexdigest()})
        previous = micros(start)
        for line in stream:
            message = json.loads(line)
            now = as_time(message["at"])
            require(micros(now) >= previous and message["sequence"] == count + 1, "Receipt or sequence gap")
            previous = micros(now)
            count += 1
            kind, value = message["kind"], message.get("value")
            key = message.get("key")
            if kind == "quote":
                q = Quote.model_validate(value)
                require(key and q.at <= now and q.upper > q.lower > 0, "Incomplete executable quote")
                recorder.market(now, {key: q}, {})
            elif kind == "index":
                instant = as_time(value[0])
                require(instant <= now and value[1] > 0, "Invalid index time")
                recorder.market(now, {}, {INDEX: (instant, value[1])})
            elif kind == "minute":
                bar = IntradayBar.model_validate(value)
                require(key and bar.at + timedelta(minutes=1) <= now, "Unfinished candle")
                recorder.market(now, {}, {}, {key: [bar]})
            else:
                require(kind in {"inputs", "profile", "context", "calendar", "decision",
                                 "session_end", "official"}, "Unknown archival field")
                if kind == "inputs":
                    snap = validate_inputs(value, session, now)
                    require(snap.source == "licensed-nse", "Identify the licensed source")
                recorder.note(now, kind, value)
            if recorder.due:
                recorder.flush()
    recorder.flush()
    result = coverage(root / str(session.day))
    result.update(license_cost_inr=fees_inr, within_budget=(fees_inr <= budget_inr)
                  if fees_inr is not None and budget_inr is not None else None)
    return result
