from datetime import date, datetime
from hashlib import sha256
import json
import math
from statistics import median, stdev

from ..domain import Bar, Candidate, Member, Snapshot


def percentiles(values: list[float]) -> dict[float, float]:
    ordered = sorted(values)
    ends = {v: i for i, v in enumerate(ordered)}
    starts = {v: i for i, v in reversed(list(enumerate(ordered)))}
    return {v: (starts[v] + i) / (2 * max(1, len(values) - 1)) for v, i in ends.items()}


def build_snapshot(
    day: date,
    prior: date,
    observed: datetime,
    members: list[Member],
    history: dict[str, list[Bar]],
    benchmark: list[Bar],
    source: str,
) -> Snapshot:
    if len({m.key for m in members}) != len(members) or len(
        {m.isin for m in members}
    ) != len(members):
        raise ValueError("Duplicate universe identifier")
    index = sorted((b for b in benchmark if b.day <= prior), key=lambda b: b.day)[-253:]
    dates = [b.day for b in index]
    valid_index = len(set(dates)) == 253 and dates[-1] == prior
    measures = []
    excluded = {}
    for member in members:
        bars = sorted(
            (b for b in history.get(member.key, []) if b.day <= prior),
            key=lambda b: b.day,
        )[-253:]
        if (
            not valid_index
            or [b.day for b in bars] != dates
            or not member.sector.strip()
        ):
            excluded[member.key] = "incomplete aligned history or sector"
            continue
        p = [b.adjusted for b in bars]
        vol = stdev(math.log(b / a) for a, b in zip(p, p[1:])) * math.sqrt(252)
        adv = median(b.close * b.volume for b in bars[-20:])
        if vol <= 1e-8 or adv <= 0:
            excluded[member.key] = "undefined risk or liquidity"
            continue
        measures.append((member, p[-1] / p[-127] - 1, p[-1] / p[0] - 1, vol, adv))
    six = percentiles([v[1] / v[3] for v in measures])
    year = percentiles([v[2] / v[3] for v in measures])
    scored = [
        ((six[a / v] + year[b / v]) / 2, m, a, b, v, adv)
        for m, a, b, v, adv in measures
    ]
    scored.sort(key=lambda x: (-x[0], x[1].key))
    rows = [
        Candidate(
            member=m, rank=i, score=s, six=a, twelve=b, volatility=v, daily_value=adv
        )
        for i, (s, m, a, b, v, adv) in enumerate(scored, 1)
    ]
    index_close = index[-1].close if valid_index else 0
    content = [
        day.isoformat(),
        prior.isoformat(),
        source,
        index_close,
        sorted(excluded.items()),
        [r.model_dump() for r in rows],
    ]
    digest = sha256(
        json.dumps(content, sort_keys=True, allow_nan=False).encode()
    ).hexdigest()
    return Snapshot(
        id=digest,
        day=day,
        prior=prior,
        observed=observed,
        expected=len(members),
        rows=rows,
        index_close=index_close,
        exclusions=excluded,
        source=source,
    )
