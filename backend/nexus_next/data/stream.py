"""Upstox V3 cash and index wire fields from the published MarketDataFeedV3.proto."""

import json
from uuid import uuid4

from google.protobuf import descriptor_pb2, descriptor_pool, message_factory
import websockets

from ..domain import Quote
from .upstox import millis


def response_type():
    schema = descriptor_pb2.FileDescriptorProto(
        name="nexus_upstox_cash_subset.proto", package="nexuswire", syntax="proto3"
    )
    fields = descriptor_pb2.FieldDescriptorProto

    def message(name, specs):
        msg = schema.message_type.add(name=name)
        for number, field, kind, many in specs:
            f = msg.field.add(name=field, number=number, label=3 if many else 1)
            if isinstance(kind, str):
                f.type, f.type_name = fields.TYPE_MESSAGE, ".nexuswire." + kind
            else:
                f.type = kind

    message(
        "Trade",
        [(1, "last", fields.TYPE_DOUBLE, False), (2, "time", fields.TYPE_INT64, False)],
    )
    message(
        "Level",
        [
            (1, "bq", fields.TYPE_INT64, False),
            (2, "bp", fields.TYPE_DOUBLE, False),
            (3, "aq", fields.TYPE_INT64, False),
            (4, "ap", fields.TYPE_DOUBLE, False),
        ],
    )
    message("Depth", [(1, "levels", "Level", True)])
    message("Cash", [(1, "trade", "Trade", False), (2, "depth", "Depth", False)])
    message("Index", [(1, "trade", "Trade", False)])
    message("Full", [(1, "cash", "Cash", False), (2, "index", "Index", False)])
    message("Feed", [(2, "full", "Full", False)])
    message("Pair", [(1, "key", fields.TYPE_STRING, False), (2, "feed", "Feed", False)])
    message(
        "Response",
        [
            (1, "kind", fields.TYPE_INT32, False),
            (2, "feeds", "Pair", True),
            (3, "timestamp", fields.TYPE_INT64, False),
        ],
    )
    return message_factory.GetMessageClass(
        descriptor_pool.DescriptorPool().Add(schema).message_types_by_name["Response"]
    )


FeedResponse = response_type()


def decode(frame):
    msg = FeedResponse.FromString(frame)
    quotes, index_marks = {}, {}
    if msg.kind != 1 or msg.timestamp <= 0:
        return quotes, index_marks
    at = millis(msg.timestamp)
    for pair in msg.feeds:
        full = pair.feed.full
        if full.HasField("index") and full.index.trade.last > 0:
            index_marks[pair.key] = (at, full.index.trade.last)
        if not full.cash.depth.levels:
            continue
        level = full.cash.depth.levels[0]
        try:
            quotes[pair.key] = Quote(
                at=at,
                last=full.cash.trade.last,
                bid=level.bp,
                ask=level.ap,
                bid_size=level.bq,
                ask_size=level.aq,
            )
        except ValueError:
            continue
    return quotes, index_marks


async def subscribe(provider, keys, on_frame):
    info = await provider.get("/v3/feed/market-data-feed/authorize")
    uri = info["authorized_redirect_uri"]
    if not uri.startswith("wss://"):
        raise ValueError("Expected TLS WebSocket")
    async with websockets.connect(uri, open_timeout=10, close_timeout=3) as socket:
        await socket.send(
            json.dumps(
                {
                    "guid": uuid4().hex,
                    "method": "sub",
                    "data": {"mode": "full", "instrumentKeys": sorted(keys)},
                }
            ).encode()
        )
        async for frame in socket:
            if isinstance(frame, bytes):
                quotes, marks = decode(frame)
                if quotes or marks:
                    await on_frame(quotes, marks)
