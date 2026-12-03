import io
from zipfile import ZipFile

import httpx
import pytest

from nexus_next.data import snapshots
from nexus_next.data.upstox import INDEX


def closing_files(history, members, prior):
    header = (
        "TradDt,FinInstrmTp,ISIN,SctySrs,OpnPric,HghPric,LwPric,ClsPric,TtlTradgVol\n"
    )
    rows = []
    for member in members:
        bar = history[member.key][-1]
        rows.append(
            f"{prior},STK,{member.isin},EQ,{bar.close},{bar.close},{bar.close},{bar.close},{bar.volume}\n"
        )
    out = io.BytesIO()
    with ZipFile(out, "w") as archive:
        archive.writestr("final.csv", header + "".join(rows))
    index = (
        "Index Name,Index Date,Closing Index Value\n"
        f"Nifty 500,{prior:%d-%m-%Y},{history[members[0].key][-1].close}\n"
    )
    return out.getvalue(), index


@pytest.mark.asyncio
async def test_vendor_t_minus_one_uses_dated_exchange_final_closes(
    rig, inputs, monkeypatch
):
    store, _, _, _ = rig
    session, snapshot, history = inputs
    members = [candidate.member for candidate in snapshot.rows]
    compressed, index = closing_files(history, members, session.prior)
    downloads = []

    async def roster(*_args):
        return members

    class Provider:
        name = "Upstox"

        def __init__(self, http):
            self.http = http

        async def candles(self, key, cutoff):
            if key == INDEX:
                key = members[0].key
            return [
                [str(bar.day), bar.close, bar.close, bar.close, bar.close, bar.volume]
                for bar in history[key]
                if bar.day < cutoff
            ]

        async def actions(self, _isin):
            return []

    def downloads_for(req):
        downloads.append(req.url.path)
        if req.url.path.endswith(".zip"):
            return httpx.Response(200, content=compressed)
        return httpx.Response(200, text=index)

    monkeypatch.setattr(snapshots, "load_universe", roster)
    async with httpx.AsyncClient(transport=httpx.MockTransport(downloads_for)) as http:
        provider = Provider(http)
        result, _ = await snapshots.collect(session, provider, store, "split_adjusted")
        assert len(result.rows) == result.expected and result.index_close > 0
        evidence = store.get("evidence/" + result.id)["closing_source"]
        assert evidence["index_supplemented"] and evidence[
            "equities_supplemented"
        ] == len(members)
        await snapshots.collect(session, provider, store, "split_adjusted")
    assert len(downloads) == 2


@pytest.mark.asyncio
async def test_unavailable_final_index_stops_before_universe_history(
    rig, inputs, monkeypatch
):
    store, _, _, _ = rig
    session = inputs[0]
    requested = []

    async def roster(*_args):
        return []

    class Provider:
        name = "Upstox"

        def __init__(self, http):
            self.http = http

        async def candles(self, key, _cutoff):
            requested.append(key)
            return []

    monkeypatch.setattr(snapshots, "load_universe", roster)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(404))
    ) as http:
        with pytest.raises(
            ValueError, match="Official prior-session closing files unavailable"
        ):
            await snapshots.collect(session, Provider(http), store, "split_adjusted")
    assert requested == [INDEX]
    assert store.get(f"nse-final-close/{session.prior}") is None
