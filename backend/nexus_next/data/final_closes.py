"""Dated NSE final closes for providers whose historical endpoint trails the session."""

import asyncio
import csv
from datetime import date, datetime
from hashlib import sha256
import io
from zipfile import BadZipFile, ZipFile

import httpx

ARCHIVE = "https://archives.nseindia.com/content"


def exchange_day(value):
    try:
        return date.fromisoformat(value.strip())
    except ValueError:
        return datetime.strptime(value.strip(), "%d-%m-%Y").date()


def cash_rows(content, day):
    timestamp = f"{day}T00:00:00+05:30"
    result = {}
    with ZipFile(io.BytesIO(content)) as archive:
        names = [name for name in archive.namelist() if name.lower().endswith(".csv")]
        if len(names) != 1:
            raise ValueError("Ambiguous NSE cash archive")
        with archive.open(names[0]) as file:
            for row in csv.DictReader(io.TextIOWrapper(file, encoding="utf-8-sig")):
                if row["FinInstrmTp"] != "STK" or row["SctySrs"] != "EQ":
                    continue
                if exchange_day(row["TradDt"]) != day:
                    raise ValueError("NSE cash archive date mismatch")
                isin = row["ISIN"].strip()
                if not isin:
                    continue
                if isin in result:
                    raise ValueError("Duplicate NSE equity close")
                result[isin] = [
                    timestamp,
                    *(
                        float(row[k])
                        for k in ("OpnPric", "HghPric", "LwPric", "ClsPric")
                    ),
                    int(row["TtlTradgVol"]),
                ]
    if not result:
        raise ValueError("NSE cash archive contained no equity closes")
    return result


def index_row(text, day):
    for row in csv.DictReader(io.StringIO(text.lstrip("\ufeff"))):
        if row["Index Name"].strip().upper() == "NIFTY 500":
            if exchange_day(row["Index Date"]) != day:
                raise ValueError("NSE index archive date mismatch")
            return [
                f"{day}T00:00:00+05:30",
                0,
                0,
                0,
                float(row["Closing Index Value"]),
                0,
            ]
    raise ValueError("Nifty 500 is missing from the NSE index archive")


async def load_final_closes(day, http, store, *, refresh=False):
    cache = f"nse-final-close/{day}"
    saved = await asyncio.to_thread(store.get, cache)
    if saved is not None and not refresh:
        return saved
    cash_url = f"{ARCHIVE}/cm/BhavCopy_NSE_CM_0_0_0_{day:%Y%m%d}_F_0000.csv.zip"
    index_url = f"{ARCHIVE}/indices/ind_close_all_{day:%d%m%Y}.csv"
    try:
        cash, index = await asyncio.gather(
            http.get(cash_url, follow_redirects=True),
            http.get(index_url, follow_redirects=True),
        )
        cash.raise_for_status()
        index.raise_for_status()
        result = {
            "cash": cash_rows(cash.content, day),
            "index": index_row(index.text, day),
            "evidence": {
                "cash_url": cash_url,
                "index_url": index_url,
                "cash_sha256": sha256(cash.content).hexdigest(),
                "index_sha256": sha256(index.content).hexdigest(),
            },
        }
    except (httpx.HTTPError, KeyError, ValueError, BadZipFile) as exc:
        raise ValueError("Official prior-session closing files unavailable") from exc
    if saved and saved != result:
        # A corrected publication is its own immutable artifact. Do not
        # alter inputs referenced by earlier snapshots or ledger entries.
        key = correction_key(day, result["evidence"])
        await asyncio.to_thread(store.put, key, result)
    else:
        await asyncio.to_thread(store.put, cache, result)
    return result


def correction_key(day, evidence):
    return f"nse-final-correction/{day}/{evidence['cash_sha256']}/{evidence['index_sha256']}"
