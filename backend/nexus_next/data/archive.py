"""Content-addressed monthly histories reused across daily paper snapshots."""

import base64
from hashlib import sha256
from itertools import groupby
import json
import zlib

from ..domain import Bar


def archive_bars(store, bars):
    keys = []
    for _, group in groupby(bars, key=lambda b: (b.day.year, b.day.month)):
        raw = json.dumps(
            [b.model_dump(mode="json") for b in group], separators=(",", ":")
        ).encode()
        key = "bar-block/" + sha256(raw).hexdigest()
        store.put(key, base64.b64encode(zlib.compress(raw)).decode())
        keys.append(key)
    return keys


def read_bars(store, keys):
    output = []
    for key in keys:
        encoded = store.get(key)
        if not encoded:
            raise ValueError("Missing historical evidence block")
        raw = zlib.decompress(base64.b64decode(encoded, validate=True))
        if "bar-block/" + sha256(raw).hexdigest() != key:
            raise ValueError("Historical evidence checksum mismatch")
        output.extend(Bar.model_validate(x) for x in json.loads(raw))
    return output


def held_returns(store, state, basis):
    """Recover the 60 aligned changes for pre-v2 holdings from the original snapshot."""
    day = state.get("last_session")
    if not day or not state.get("snapshot"):
        return {}
    inputs = store.get("swing-prices/" + state["snapshot"]) or {}
    expected = inputs.get("days", [])[-61:]
    if len(expected) != 61:
        return {}
    rows = {key: inputs.get("rows", {}).get(key, {}) for key in state["positions"]}
    ids = {
        key: f"history/v3/{state['source']}/{day}/{basis}/{key.split('|')[-1]}"
        for key in rows if len(rows[key].get("returns_60", [])) != 60
    }
    if ids:
        history = store.get_many(ids.values())
        blocks = {key: history[doc]["blocks"][-5:] for key, doc in ids.items() if doc in history}
        bundle = store.get_many({part for keys in blocks.values() for part in keys})
        for key, keys in blocks.items():
            tail = read_bars(bundle, keys)[-61:]
            if [str(item.day) for item in tail] == expected:
                rows[key]["returns_60"] = [round(b.adjusted / a.adjusted - 1, 10)
                                           for a, b in zip(tail, tail[1:])]
    return {"rows": rows}
