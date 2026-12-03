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
