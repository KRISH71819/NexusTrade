"""Candle-only study of signal frequency and subsequent moves. No simulated fills."""

import argparse
from collections import defaultdict
from datetime import date, timedelta
import json
from pathlib import Path
from statistics import mean, median

from ..data.upstox import INDEX
from ..domain import Session
from ..policy import BASE, digest
from ..signals.adaptive import detect
from ..signals.regime import analyze
from ..store import SQLiteStore
from .candles import dated_inputs, inspect

# The forward columns are read only after the signal. The observation window ends
# well before square-off. Missing minutes are never interpolated.
QUERY = """
WITH comparable AS (
    SELECT instrument, d FROM candles WHERE interval_min=5 AND d < $day AND minute_id=0
    QUALIFY row_number() OVER (PARTITION BY instrument ORDER BY d DESC) <= 20
), profile AS (
    SELECT instrument, minute_id, median(volume) AS normal
    FROM candles JOIN comparable USING(instrument,d)
    WHERE interval_min=5 GROUP BY 1,2 HAVING count(*)=20
), current_day AS (
    SELECT * FROM candles WHERE interval_min=1 AND d=$day AND minute_id BETWEEN 0 AND 344
), bars AS (
    SELECT instrument, minute_id // 5 * 5 AS start_id, count(*) AS size,
           arg_max("close", minute_id) AS last_price, min(low) AS bottom, max(high) AS top,
           sum((high+low+"close") / 3 * volume) AS weighted, sum(volume) AS vol
    FROM current_day GROUP BY 1,2
), running AS (
    SELECT bars.*, sum(size) OVER w AS covered,
           max(top) FILTER (WHERE start_id < 15) OVER w AS opening_high,
           min(bottom) FILTER (WHERE start_id < 15) OVER w AS opening_low,
           sum(weighted) OVER w / nullif(sum(vol) OVER w,0) AS vwap
    FROM bars WINDOW w AS (PARTITION BY instrument ORDER BY start_id ROWS UNBOUNDED PRECEDING)
), state AS (
    SELECT running.*, lag(last_price) OVER w AS previous, lag(vwap) OVER w AS previous_vwap,
           lag(top) OVER w AS previous_high, lag(bottom) OVER w AS previous_low
    FROM running WINDOW w AS (PARTITION BY instrument ORDER BY start_id)
)
SELECT s.instrument, s.start_id+5 AS cutoff, s.last_price, s.opening_high, s.opening_low, s.vwap,
       s.previous, s.previous_vwap, s.previous_high, s.previous_low, s.vol/nullif(p.normal,0),
       future_start.open, future_end."close"
FROM state s
LEFT JOIN profile p ON p.instrument=s.instrument AND p.minute_id=s.start_id
LEFT JOIN current_day future_start ON future_start.instrument=s.instrument AND future_start.minute_id=s.start_id+6
LEFT JOIN current_day future_end ON future_end.instrument=s.instrument AND future_end.minute_id=s.start_id+34
WHERE s.covered=s.start_id+5 AND s.start_id BETWEEN 15 AND 310
ORDER BY cutoff, s.instrument
"""


def outcomes(values):
    return {
        "observations": len(values), "mean_move_bps": round(mean(values) * 1e4, 2) if values else None,
        "median_move_bps": round(median(values) * 1e4, 2) if values else None,
        "positive_pct": round(100 * sum(v > 0 for v in values) / len(values), 2) if values else None,
    }


def study(store, path):
    import duckdb

    result = inspect(path)
    contents = json.loads(path.read_text(encoding="utf-8"))
    files = [str(path.parent / name) for name in contents["files"]]
    days = result["dated_sessions"]
    stored = list(dated_inputs(store, date.fromisoformat(days[0]), date.fromisoformat(days[-1])))
    # Older snapshots did not retain index_returns. Rebuild from dated prior
    # observations, never from the current or subsequent session.
    first = stored[0][0].prior
    saved_index = {item[0][:10]: item[4] for item in (store.get(f"diagnostics/index/{first}") or [])
                   if item[0][:10] <= str(first)}
    labels, decisions = defaultdict(list), []
    summary = []
    with duckdb.connect(config={"threads": 2, "memory_limit": "1GB"}) as db:
        db.execute("""CREATE TEMP TABLE candles AS
          SELECT *, local_time::DATE AS d, hour(local_time)*60+minute(local_time)-555 AS minute_id
          FROM (SELECT *, "at" AT TIME ZONE 'Asia/Kolkata' AS local_time FROM read_parquet(?))""", [files])
        for snapshot, prices in stored:
            day = str(snapshot.day)
            row = {"day": day, "eligible": len(snapshot.rows), "scans": 0, "breakout": 0, "pullback": 0}
            summary.append(row)
            if not prices:
                row["reconstructed"] = True
                prices = store.get("diagnostics/prices/" + snapshot.id)
            if not prices:
                row["gap"] = "Prior indicators missing"
                continue
            saved_index[str(snapshot.prior)] = snapshot.index_close
            if len(prices.get("index_returns", [])) < 60:
                dates = prices["days"][-61:]
                if dates[-1] != str(snapshot.prior) or not all(d in saved_index for d in dates):
                    row["gap"] = "Prior aligned index history missing"
                    continue
                prices["index_returns"] = [saved_index[b] / saved_index[a] - 1
                                           for a, b in zip(dates, dates[1:])]
                row["reconstructed"] = True
            actions = store.get("evidence/" + snapshot.id)["actions"]
            opens, closes = store.get("nse-hours/" + day)["hours"]
            session = Session(day=day, prior=snapshot.prior, opens=opens, closes=closes, week_first=False,
                              month_first=False, week_last=False)
            grouped, indices, future = defaultdict(dict), {}, {}
            for k, t, last, high, low, vwap, previous, prev_vwap, prior_high, prior_low, rv, later, end in (
                    db.execute(QUERY, {"day": snapshot.day}).fetchall()):
                if k == INDEX:
                    indices[t] = last
                elif vwap and rv is not None:
                    grouped[t][k] = {"close": last, "high": high, "low": low, "vwap": vwap, "relative": rv,
                                     "prior_close": previous, "prior_vwap": prev_vwap,
                                     "prior_high": prior_high, "prior_low": prior_low}
                    future[k, t] = (later, end)
            book, seen = {}, set()
            for t in sorted(grouped):
                at = session.opens + timedelta(minutes=t)
                view = {"cutoff": at, "rows": grouped[t], "index": indices.get(t), "index_at": at}
                market, strengths = analyze(snapshot, prices, view, at, actions=actions)
                if not market["valid"]:
                    continue
                row["scans"] += 1
                for k, relative in strengths.items():
                    bar = grouped[t][k]
                    setup = detect(book, k, bar, at, BASE)
                    if not setup or (k, setup) in seen:
                        continue
                    seen.add((k, setup))
                    if relative["vs_index"] <= 0 or relative["vs_sector"] <= 0 or market["cap"] <= 0:
                        continue
                    if setup == "pullback" and (market["condition"] == "weak" or market["move"] <= 0
                                                or relative["sector"] <= 0):
                        continue
                    row[setup] += 1
                    decisions.append((day, k, setup, t))
                    later, end = future[k, t]
                    if later and end:
                        labels[setup].append(end / later - 1)
    result.update(daily=summary, setups={kind: outcomes(labels[kind]) for kind in ("breakout", "pullback")},
                  dataset=digest(contents), decision_hash=digest(decisions),
                  measurement="Uncosted price movement from minute +1 open to minute +29 close. No orders or fills.",
                  restrictions=["No historical depth", "No historical receipt timestamps",
                                "No claim of executable returns", "No model selection on this sample"])
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--cache", type=Path, required=True)
    args = parser.parse_args()
    store = SQLiteStore(args.cache)
    try:
        report = study(store, args.manifest)
        body = json.dumps(report, indent=2, allow_nan=False)
        args.manifest.with_suffix(".study.json").write_text(body, encoding="utf-8")
        print(body)
    finally:
        store.close()


if __name__ == "__main__":
    main()
