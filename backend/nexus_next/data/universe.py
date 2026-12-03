import csv
import gzip
import io
import json

from ..domain import Member

CONSTITUENTS = "https://www.niftyindices.com/IndexConstituent/ind_nifty500list.csv"
INSTRUMENTS = "https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz"


def members(csv_text, instrument_bytes):
    if instrument_bytes[:2] == b"\x1f\x8b":
        instrument_bytes = gzip.decompress(instrument_bytes)
    master = {
        r["isin"]: r
        for r in json.loads(instrument_bytes)
        if r.get("segment") == "NSE_EQ"
        and r.get("instrument_type") == "EQ"
        and r.get("isin")
    }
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
