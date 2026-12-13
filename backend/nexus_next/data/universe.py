import csv
from datetime import datetime
import gzip
from hashlib import sha256
import io
import json
import os
from pathlib import Path

import httpx

from ..domain import IST, Member

CONSTITUENTS = (
    "https://archives.nseindia.com/content/indices/ind_nifty500list.csv",
    "https://www.niftyindices.com/IndexConstituent/ind_nifty500list.csv",
    "https://nsearchives.nseindia.com/content/indices/ind_nifty500list.csv",
)
INSTRUMENTS = "https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz"


def equity_instruments(instrument_bytes):
    if instrument_bytes[:2] == b"\x1f\x8b":
        instrument_bytes = gzip.decompress(instrument_bytes)
    return [
        r
        for r in json.loads(instrument_bytes)
        if r.get("segment") == "NSE_EQ"
        and r.get("instrument_type") == "EQ"
        and r.get("isin")
    ]


def members(csv_text, instrument_bytes):
    master = {r["isin"]: r for r in equity_instruments(instrument_bytes)}
    output = []
    for item in csv.DictReader(io.StringIO(csv_text.lstrip("\ufeff"))):
        isin = item["ISIN Code"].strip()
        r = master.get(isin)
        # Keep unmatched constituents in the denominator. Historical input is unavailable.
        output.append(
            Member(
                key=r["instrument_key"] if r else "unmapped:" + isin,
                symbol=item["Symbol"].strip(),
                isin=isin,
                sector=item["Industry"].strip(),
                tick=float(r["tick_size"]) / 100 if r else 0.05,
            )
        )
    if (
        len(output) < 500
        or len({r.key for r in output}) != len(output)
        or len({r.isin for r in output}) != len(output)
    ):
        raise ValueError("Incomplete or ambiguous Nifty 500 membership")
    return output


async def fetch_universe(day, http):
    instrument_response = await http.get(INSTRUMENTS, follow_redirects=True)
    instrument_response.raise_for_status()
    instruments = instrument_response.content
    directory = os.getenv("NEXUS_CONSTITUENTS_DIR")
    local = Path(directory) / f"{day}.csv" if directory else None
    last_modified = None
    if local and local.is_file():
        roster = local.read_bytes()
        dated = members(roster.decode("utf-8-sig"), instruments)
        source = "operator-dated NSE constituent file"
    else:
        for source in CONSTITUENTS:
            try:
                response = await http.get(
                    source,
                    follow_redirects=True,
                    headers={"Accept": "text/csv,application/csv,*/*;q=0.1"},
                )
                response.raise_for_status()
                roster = response.content
                dated = members(response.text, instruments)
                source = str(response.url)
                last_modified = response.headers.get("Last-Modified")
                break
            except (httpx.HTTPError, KeyError, ValueError, AttributeError):
                continue
        else:
            raise ValueError(
                "Official universe unavailable. Supply a dated official constituent file."
            )
    return {
        "observed": datetime.now(IST).isoformat(),
        "auction_keys": sorted({
            item["underlying_key"] for item in json.loads(gzip.decompress(instruments)
                if instruments[:2] == b"\x1f\x8b" else instruments)
            if item.get("segment") == "NSE_FO" and item.get("instrument_type") == "FUT"
            and (item.get("underlying_key") or "").startswith("NSE_EQ|")
        }),
        "source": source,
        "last_modified": last_modified,
        "roster_sha256": sha256(roster).hexdigest(),
        "instrument_sha256": sha256(instruments).hexdigest(),
        "members": [member.model_dump() for member in dated],
        "names": {
            row["Symbol"].strip(): row["Company Name"].strip()
            for row in csv.DictReader(io.StringIO(roster.decode("utf-8-sig")))
            if row.get("Symbol") and row.get("Company Name")
        },
    }
