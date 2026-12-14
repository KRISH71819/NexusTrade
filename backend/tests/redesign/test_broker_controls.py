"""Real worker and API paths with an isolated journal and a fake Dhan transport."""

import base64
from copy import deepcopy
from datetime import datetime, timedelta
import json

from fastapi.testclient import TestClient
import httpx
import pytest

from nexus_next import ENGINE
from nexus_next.api import create_app
from nexus_next.broker import (BrokerAction, EntryPause, StatementRequest, action_status, broker_version,
                               collect_statement, pause_entries, queue_control, request_statement, statement_view)
from nexus_next.data.dhan import DhanAccount
from nexus_next.dhan_tokens import DhanSession, credential_state, expiration
from nexus_next.domain import IST
from nexus_next.live import LivePilot, mode_state, readiness, switch
from nexus_next.policy import implementation
from nexus_next.research.backup import disarm_restored_books
from nexus_next.settings import Settings
from nexus_next.store import SQLiteStore

CLIENT = "8000076543"
SECRET = "never-write-this-token"
KEY = "a" * 24
OPERATOR = {"Authorization": "Bearer operator"}
INACTIVE = {"kill": "inactive", "pnl": {"status": "inactive"}}


def heartbeat(now, **kwargs):
    return {"account_key": KEY, "account_suffix": CLIENT[-4:], "at": now.isoformat(), "cash": 1_000_000,
            "risk": "normal", "ready": True, "controls": deepcopy(INACTIVE),
            "build": implementation(), "policy": "nse-adaptive-v2",
            "open_orders": 0, "open_positions": 0, "unresolved": 0, **kwargs}


def command(store, action="kill_on", **more):
    view = store.read("live-account")[1]
    return BrokerAction(account_key=view["account_key"], expected=broker_version(view),
                        confirm_real_account=True, epoch=mode_state(store)[1]["epoch"], action=action, **more)


def test_api_requires_authentication_confirmation_and_matching_broker_state(tmp_path):
    store = SQLiteStore(tmp_path / "app.db")
    url = "/api/dhan/control"
    with TestClient(create_app(Settings(token="operator", scheduler=False), store=store)) as client:
        paper = store.read("paper")
        assert store.commit("live-account", 0, heartbeat(datetime.now(IST)), [])
        payload = command(store).model_dump()
        for route in (url, "/api/dhan/entries", "/api/dhan/statements"):
            assert client.post(route, json=payload).status_code == 401
        assert client.get("/api/dhan/statements").status_code == 401
        for patch, code in [
            ({"account_key": "b"*24}, 409), ({"confirm_real_account": False}, 409),
            ({"confirm_real_account": 1}, 422), ({"expected": "b"*64}, 409), ({"epoch": 2}, 409),
            ({"action": "kill_off"}, 409), ({"action": "buy"}, 422), ({"action": "pnl_set"}, 422),
            ({"action": "pnl_stop"}, 409), ({"settings": {"profit_inr": 10, "loss_inr": 5, "enable_kill": True}}, 422),
            ({"action": "pnl_set", "settings": {"profit_inr": True, "loss_inr": -1, "enable_kill": 1}}, 422),
            ({"access_token": "never"}, 422),
        ]:
            assert client.post(url, json={**payload, **patch}, headers=OPERATOR).status_code == code
        assert store.read("operator-mode") == (0, None)
        first = client.post(url, json=payload, headers=OPERATOR)
        assert first.status_code == 202 and first.json()["state"] == "queued"
        assert client.post(url, json=payload, headers=OPERATOR).json() == first.json()
        assert len(store.events("operator-mode", "broker_control")) == 1
        data = client.get("/api/dashboard", headers=OPERATOR).json()
        assert data["live"]["panel"]["pending"] and not data["live"]["enabled"]
        assert data["mode"] == "paper" and data["live"]["panel"]["command"] == first.json()
        assert client.post("/api/trading/mode", headers=OPERATOR, json={
            "mode": "live", "account_key": KEY, "cap_inr": 1000, "confirm_real_orders": True}).status_code == 409
        assert store.read("paper") == paper and not store.read("live-ledger")[1]


@pytest.mark.parametrize("patch", [
    {"open_positions": 1}, {"open_orders": 1}, {"unresolved": 1}, {"positions": {"A": {"qty": 12}}},
    {"build": "old"}, {"policy": "old"}, {"controls": {"kill": "unknown", "pnl": {"status": "unknown"}}},
    {"at": "2020-01-01T12:30:00+05:30"}, {"open_orders": None},
])
def test_kill_switch_rejects_unverified_or_non_flat_accounts(rig, patch):
    store, _, _, now = rig
    store.commit("live-account", 0, heartbeat(now, **patch), [])
    with pytest.raises(ValueError):
        queue_control(store, command(store), now)
    assert not store.read("operator-mode")[1]


class FakeDhan:
    def __init__(self):
        self.kill = "INACTIVE"
        self.pnl = {"pnlExitStatus": "INACTIVE"}
        self.mutations = []
        self.failure = ""
        self.positions = []
        self.orders = []
        self.endpoint_reads = []

    def __call__(self, request):
        route = request.url.path.removeprefix("/v2/")
        assert request.url.host == "api.dhan.co" and request.headers["access-token"] == SECRET
        if request.method == "GET":
            self.endpoint_reads.append(route)
            if route == "killswitch" and self.failure == "unavailable":
                return httpx.Response(503)
            if route.startswith("trades/"):
                assert route.endswith("/0")
                return httpx.Response(200, json=[{"customSymbol": "ABC", "tradedPrice": 112.5, "tradedQuantity": 1,
                                                 "brokerageCharges": 2.01, "stt": 0.50, "dhanClientId": CLIENT}])
            if route == "ledger":
                assert set(request.url.params) == {"from-date", "to-date"}
                return httpx.Response(200, json=[{"narration": SECRET, "dhanClientId": CLIENT,
                                                 "debit": "1.27", "credit": "0", "runbal": "1000.81"}])
            return httpx.Response(200, json={
                "ip/getIP": {"primaryIP": "192.0.2.10", "secondaryIP": None},
                "fundlimit": {"dhanClientId": CLIENT, "availabelBalance": 30000, "withdrawableBalance": 27000,
                              "utilizedAmount": 25.27, "collateralAmount": 500, "private": SECRET},
                "positions": self.positions, "orders": self.orders,
                "trades": [{"tradingSymbol": "XYZ", "tradedQuantity": 3, "tradedPrice": 100.01,
                            "orderId": SECRET, "dhanClientId": CLIENT}],
                "holdings": [{"tradingSymbol": "TEST", "totalQty": 5, "securityId": "10",
                              "avgCostPrice": 127.67, "availableQty": 4, "isin": SECRET}],
                "killswitch": {"dhanClientId": CLIENT, "killSwitchStatus": self.kill}, "pnlExit": self.pnl,
            }[route])
        assert route in ("killswitch", "pnlExit")
        self.mutations.append((request.method, route))
        if self.failure == "reject":
            return httpx.Response(400, json={"error": SECRET})
        if self.failure == "timeout":
            raise httpx.ReadTimeout("response lost", request=request)
        if route == "killswitch":
            assert not request.content and request.method == "POST"
            value = request.url.params["killSwitchStatus"]
            self.kill = {"ACTIVATE": "ACTIVE", "DEACTIVATE": "INACTIVE"}[value]
            if self.failure == "lost":
                raise httpx.ReadTimeout("response lost", request=request)
            return httpx.Response(200, json={"killSwitchStatus": value})
        if request.method == "DELETE":
            self.pnl = {"pnlExitStatus": "INACTIVE"}
        else:
            body = json.loads(request.content)
            assert body == {"dhanClientId": CLIENT, "profitValue": 1500, "lossValue": 500,
                            "productType": ["INTRADAY"], "enableKillSwitch": True}
            self.pnl = {"pnlExitStatus": "ACTIVE", "productType": "INTRADAY", "profit": 1500,
                        "loss": 500, "enableKillSwitch": True}
        return httpx.Response(200, json=self.pnl)


def pilot(store, http, now):
    return LivePilot(store, DhanAccount(http, CLIENT, SECRET),
                     {"account_id": CLIENT, "engine": ENGINE}, lambda: now[0])


@pytest.mark.asyncio
async def test_broker_kill_rechecks_at_dispatch_disarms_and_never_restarts_live(rig):
    store = rig[0]
    now, api = [rig[-1]], FakeDhan()
    async with httpx.AsyncClient(transport=httpx.MockTransport(api)) as http:
        worker = pilot(store, http, now)
        async def tick():
            await worker.cycle(now[0], None, None, {"A": "1"})
            return store.read("live-account")[1]
        initial = await tick()
        assert not api.mutations and readiness(store, now[0])[0]
        assert initial["details"]["funds"]["used"] == 2527
        assert initial["details"]["holdings"][0]["avg"] == 12767
        assert initial["details"]["trades"][0]["price"] == 10001
        assert initial["ip_status"] == "registered"
        assert not any(s in json.dumps(initial) for s in [SECRET, CLIENT, "192.0.2.10"])
        switch(store, "live", now[0], 100_000, True, account_key=worker.account_key)
        queue_control(store, command(store), now[0])
        assert mode_state(store)[1]["mode"] == "paper"
        api.orders = [{"orderStatus": "PENDING", "orderId": "1"}]
        await tick()
        assert mode_state(store)[1]["command"]["state"] == "rejected" and not api.mutations
        api.orders = []
        await tick()
        queue_control(store, command(store), now[0])
        assert (await tick())["controls"]["kill"] == "active"
        assert mode_state(store)[1]["command"]["state"] == "verified"
        assert not readiness(store, now[0])[0]
        queue_control(store, command(store, "kill_off"), now[0])
        assert (await tick())["controls"]["kill"] == "inactive"
        assert mode_state(store)[1]["mode"] == "paper" and readiness(store, now[0])[0]
        assert api.mutations == [("POST","killswitch"), ("POST","killswitch")]
        switch(store, "live", now[0], 100_000, True, account_key=worker.account_key)
        api.kill = "ACTIVE"
        await tick()
        api.kill = "INACTIVE"
        await tick()
        assert mode_state(store)[1]["mode"] == "paper" and len(api.mutations) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("failure,expected", [
    ("timeout","sent"), ("lost","verified"), ("reject","rejected"), ("unavailable","rejected")])
async def test_no_duplicate_broker_request_after_errors_or_worker_restart(rig, failure, expected):
    store = rig[0]
    now, api = [rig[-1]], FakeDhan()
    async with httpx.AsyncClient(transport=httpx.MockTransport(api)) as http:
        worker = pilot(store, http, now)
        await worker.cycle(now[0], None, None, {"A": "1"})
        queue_control(store, command(store), now[0])
        api.failure = failure
        await worker.cycle(now[0], None, None, {"A": "1"})
        assert mode_state(store)[1]["command"]["state"] == expected
        now[0] += timedelta(minutes=1)
        restarted = pilot(store, http, now)
        await restarted.cycle(now[0], None, None, {"A":"1"})
        assert len(api.mutations) == (0 if failure == "unavailable" else 1)
        assert mode_state(store)[1]["command"]["state"] == ("unknown" if expected == "sent" else expected)
        assert SECRET not in json.dumps(mode_state(store)[1])


@pytest.mark.asyncio
async def test_commands_expire_on_disconnect_and_are_discarded_on_backup_restore(rig):
    store = rig[0]
    now, api = [rig[-1]], FakeDhan()
    async with httpx.AsyncClient(transport=httpx.MockTransport(api)) as http:
        worker = pilot(store, http, now)
        await worker.cycle(now[0], None, None, {"A": "1"})
        pending = queue_control(store, command(store), now[0])
        now[0] += timedelta(minutes=1)
        assert action_status(pending, now[0])["state"] == "expired"
        await worker.cycle(now[0], None, None, {"A": "1"})
        assert not api.mutations and mode_state(store)[1]["command"]["state"] == "expired"
        queue_control(store, command(store), now[0])
        disarm_restored_books(store)
        await worker.cycle(now[0], None, None, {"A": "1"})
        assert not api.mutations and not mode_state(store)[1].get("command")


@pytest.mark.asyncio
async def test_intraday_pnl_exit_readback_and_statements_are_account_bound(rig):
    store = rig[0]
    now, api = [rig[-1]], FakeDhan()
    async with httpx.AsyncClient(transport=httpx.MockTransport(api)) as http:
        worker = pilot(store, http, now)
        await worker.cycle(now[0], None, None, {"A":"1"})
        config = {"profit_inr": 1500, "loss_inr": 500, "enable_kill": True}
        queue_control(store, command(store, "pnl_set", settings=config), now[0])
        await worker.cycle(now[0], None, None, {"A":"1"})
        assert mode_state(store)[1]["command"]["state"] == "verified"
        pnl = store.read("live-account")[1]["controls"]["pnl"]
        assert pnl == {"status":"active", "products":["INTRADAY"], "profit":150000, "loss":50000, "kill":True}
        with pytest.raises(ValueError):
            queue_control(store, command(store, "pnl_set", settings=config), now[0])
        queue_control(store, command(store, "pnl_stop"), now[0])
        await worker.cycle(now[0], None, None, {"A":"1"})
        assert api.mutations == [("POST","pnlExit"), ("DELETE","pnlExit")]
        today = now[0].date()
        query = StatementRequest(start=today-timedelta(days=6), end=today, page=0, account_key=worker.account_key)
        for extra in ({"start": today-timedelta(days=31)}, {"end": today+timedelta(days=1)}, {"account_key": KEY}):
            with pytest.raises(ValueError):
                request_statement(store, query.model_copy(update=extra), now[0])
        request_statement(store, query, now[0])
        assert not statement_view(store, KEY, now[0])
        await collect_statement(store, worker.account, worker.account_key, now[0])
        report = statement_view(store, worker.account_key, now[0])
        assert report["state"] == "ready" and report["trades"][0]["charges"] == 251
        assert report["ledger"][0]["balance"] == 100081
        assert all(s not in json.dumps(report) for s in (SECRET, CLIENT))
        assert len(api.mutations) == 2


def test_entry_pause_allows_disconnected_operator_to_block_buys_and_requires_fresh_resume(rig):
    store, _, _, now = rig
    store.commit("live-account", 0, heartbeat(now), [])
    mode = switch(store, "live", now, 100_000, True, account_key=KEY)
    req = EntryPause(paused=True, epoch=mode["epoch"], revision=0, account_key=KEY, confirm_real_account=True)
    stale = now + timedelta(minutes=2)
    pause_entries(store, req, stale)
    assert mode_state(store)[1]["buys_paused"] and mode_state(store)[1]["mode"] == "live"
    resume = req.model_copy(update={"paused":False, "revision":1})
    with pytest.raises(ValueError):
        pause_entries(store, resume, stale)
    store.commit("live-account", 1, heartbeat(stale), [])
    assert not pause_entries(store, resume, stale)["buys_paused"]
    with pytest.raises(ValueError):
        pause_entries(store, req, stale)


@pytest.mark.asyncio
async def test_dashboard_only_connection_handles_empty_account_without_enabling_orders(rig):
    from nexus_next.dhan_dashboard import DashboardConnection
    from nexus_next.live import release_readiness

    store, _, _, now = rig
    mock = FakeDhan()
    mock.kill = ""
    mock.pnl = {"status": "success", "message": "No active PNL tracking found"}
    empty = {"errorCode": "DH-1111", "errorType": "HOLDING_ERROR", "errorMessage": "No holdings available"}

    def respond(req):
        assert req.method == "GET"
        if req.url.path == "/v2/holdings":
            return httpx.Response(500, json=empty)
        if req.url.path == "/v2/ip/getIP":
            return httpx.Response(200, json=[{"status": "ERROR", "message": "Something went wrong"}])
        return mock(req)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        account = DhanAccount(http, CLIENT, SECRET)
        bridge = DashboardConnection(store, account, DhanSession(account), lambda: now)
        assert await bridge.refresh()
        report = store.read("live-account")[1]
        assert report["account_only"] and not report["ready"]
        assert report["details"]["holdings"] == [] and report["ip_status"] == "unknown"
        assert report["controls"] == {"kill": "unreported", "pnl": {"status": "inactive"}}
        assert not release_readiness(None, report, now)[0]
        assert CLIENT not in json.dumps(report) and SECRET not in json.dumps(report)
        assert not mock.mutations and not store.read("live-ledger")[1]
        empty.update(errorMessage="Ledger error")
        with pytest.raises(httpx.HTTPStatusError):
            await bridge.refresh()
        assert store.commit("operator-mode", 0, {"mode": "live"}, [])
        assert not await bridge.refresh()


@pytest.mark.asyncio
async def test_blank_verified_flag_can_request_a_block_but_cannot_enable_trading(rig):
    from nexus_next.dhan_dashboard import DashboardConnection

    store, _, _, at = rig
    now = [at]
    api = FakeDhan()
    api.kill = ""
    async with httpx.AsyncClient(transport=httpx.MockTransport(api)) as http:
        account = DhanAccount(http, CLIENT, SECRET)
        connection = DashboardConnection(store, account, DhanSession(account), lambda: now[0])
        assert await connection.refresh()
        assert not readiness(store, now[0])[0]
        with pytest.raises(ValueError):
            queue_control(store, command(store, "kill_off"), now[0])
        with pytest.raises(ValueError):
            queue_control(store, command(store, "pnl_set", settings={
                "profit_inr": 1500, "loss_inr": 500, "enable_kill": True}), now[0])
        api.orders = [{"orderStatus": "PENDING"}]
        assert await connection.refresh()
        with pytest.raises(ValueError):
            queue_control(store, command(store), now[0])
        api.orders = []
        assert await connection.refresh()
        queue_control(store, command(store), now[0])
        assert not api.mutations
        now[0] += timedelta(seconds=1)
        assert await connection.refresh()
        assert api.mutations == [("POST", "killswitch")]
        assert mode_state(store)[1]["command"]["state"] == "verified"
        assert mode_state(store)[1]["mode"] == "paper"
        assert not store.read("live-ledger")[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [
    {"killSwitchStatus": ""}, {"killSwitchStatus": "", "dhanClientId": "different"},
    {"killSwitchStatus": None, "dhanClientId": CLIENT},
    {"killSwitchStatus": "", "dhanClientId": CLIENT, "status": "ERROR"},
])
async def test_untrusted_kill_results_block_commands(reply):
    def respond(request):
        assert request.method == "GET"
        return httpx.Response(200, json=reply)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        assert (await DhanAccount(http, CLIENT, SECRET).controls())["kill"] == "unknown"


def token(expires):
    payload = json.dumps({"exp":int(expires.timestamp())}).encode()
    return "qa." + base64.urlsafe_b64encode(payload).decode().rstrip("=") + ".private"


def test_renewal_window_and_restart_display_are_account_bound():
    today = datetime(2026, 12, 14, 11, tzinfo=IST)
    end = today.replace(hour=20, minute=1, second=28)
    account = DhanAccount(None, CLIENT, token(end))
    auth = DhanSession(account, automatic=True)
    when = datetime.fromisoformat(auth.status(today)["next_renewal_at"])
    assert when == end - timedelta(hours=4)
    assert auth.due(when) and not auth.due(when - timedelta(seconds=1))
    auth.expiry = when + timedelta(hours=24)
    auth.renewed_at = when
    previous = {"account_key": KEY, "authorization": auth.status(when)}
    assert auth.next_renewal(when) == (today + timedelta(days=1)).replace(hour=7)
    restarted = DhanSession(DhanAccount(None, CLIENT, token(auth.expiry)), automatic=True)
    restarted.restore_renewal(previous, "other-account", when)
    assert not restarted.renewed_at
    restarted.restore_renewal(previous, KEY, when)
    assert restarted.renewed_at == when and not restarted.verified
    auth.restore_renewal(previous, KEY, when)
    assert not auth.next_renewal(auth.expiry)
    assert not DhanSession(account).next_renewal(today)


@pytest.mark.asyncio
async def test_slow_dashboard_poll_retries_without_publishing_stale_controls(rig):
    from nexus_next.dhan_dashboard import DashboardConnection

    store, _, _, at = rig
    now = [at]
    api = FakeDhan()

    def delayed(request):
        if request.url.path == "/v2/ip/getIP":
            now[0] += timedelta(seconds=31)
        return api(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(delayed)) as http:
        account = DhanAccount(http, CLIENT, SECRET)
        bridge = DashboardConnection(store, account, DhanSession(account), lambda: now[0])
        assert await bridge.refresh()
        snapshot = store.read("live-account")[1]
        assert "slow" in snapshot["reason"] and not snapshot.get("controls")
        assert await bridge.refresh()
        assert store.read("live-account")[1]["controls"] == INACTIVE and not api.mutations


class Vault:
    def __init__(self, fail=False):
        self.saved, self.fail = [], fail
    def save(self, value):
        if self.fail:
            raise OSError("vault unavailable")
        self.saved.append(value)


@pytest.mark.asyncio
@pytest.mark.parametrize("hour,left,renew", [(1, 14, False), (8, 8, True), (14, 2, True), (22, 3, True)])
async def test_automatic_web_rotation_keeps_tokens_local_and_uses_correct_headers(hour, left, renew):
    now = datetime(2026, 12, 13, hour, tzinfo=IST)
    before, after = token(now+timedelta(hours=left)), token(now+timedelta(hours=24))
    calls = []
    def serve(request):
        calls.append(request.url.path)
        assert not request.url.query and request.method == "GET" and request.headers["access-token"] == before
        if request.url.path.endswith("/fundlimit"):
            return httpx.Response(200, json={"dhanClientId": CLIENT})
        assert request.url.path == "/v2/RenewToken" and request.headers["dhanClientId"] == CLIENT
        return httpx.Response(200, json={"accessToken": after, "dhanClientId": CLIENT})
    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as http:
        account, vault = DhanAccount(http, CLIENT, before), Vault()
        auth = DhanSession(account, vault=vault)
        await auth.maintain(now)
        await auth.maintain(now+timedelta(seconds=10))
        assert calls.count("/v2/RenewToken") == int(renew)
        assert account.headers["access-token"] == (after if renew else before)
        assert vault.saved == [account.headers["access-token"]]
        status = auth.status(now)
        assert status["state"] == "automatic" and status["storage"] == "windows"
        assert bool(status["renewed_at"]) == renew
        assert all(t not in json.dumps(status) for t in (before, after, CLIENT))


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["expired", "timeout", "wrong", "unchanged", "vault", "manual"])
async def test_failed_renewals_and_expired_credentials_are_reported_without_leaks(case):
    now = datetime(2026,12,13,10,tzinfo=IST)
    old = token(now + timedelta(hours=-1 if case == "expired" else 1))
    new = token(now + timedelta(hours=24))
    calls = []
    def serve(r):
        if r.url.path.endswith("fundlimit"):
            return httpx.Response(200,json={"dhanClientId":CLIENT})
        calls.append(r.url.path)
        if case == "timeout":
            raise httpx.ReadTimeout(old)
        return httpx.Response(200,json={"dhanClientId": "bad" if case == "wrong" else CLIENT,
                                      "accessToken": old if case == "unchanged" else new})
    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as http:
        account, vault = DhanAccount(http, CLIENT, old), Vault(fail=case == "vault")
        auth = DhanSession(account, vault=None if case == "manual" else vault)
        if case == "expired":
            with pytest.raises(ValueError):
                await auth.maintain(now)
            assert not calls and auth.status(now)["state"] == "expired"
        else:
            await auth.maintain(now)
            if case in {"timeout", "wrong", "unchanged"}:
                assert not vault.saved and not auth.verified
            await auth.maintain(now+timedelta(seconds=1))
            status = auth.status(now)
            if case == "vault":
                assert status["storage"] == "save_failed" and account.headers["access-token"] == new
            elif case == "manual":
                assert not calls and status["state"] == "manual"
            else:
                assert len(calls) == 1 and status["state"] == "renewal_failed"
                # Only the original token is saved after a fresh successful
                # fund-limit response proves Dhan still accepts it.
                assert account.headers["access-token"] == old and vault.saved == [old]
            assert all(t not in json.dumps(status) for t in (old,new,CLIENT))
    assert expiration("bad..format") is None and credential_state(None) == "missing"


@pytest.mark.asyncio
async def test_lost_renewal_reply_with_revoked_original_token_never_persists_or_trades():
    now = datetime(2026, 12, 13, 10, tzinfo=IST)
    first = token(now + timedelta(hours=1))
    paths = []
    def serve(request):
        paths.append(request.url.path)
        if request.url.path == "/v2/RenewToken":
            raise httpx.ReadTimeout("Lost renewal reply", request=request)
        if len(paths) == 1:
            return httpx.Response(200, json={"dhanClientId": CLIENT})
        return httpx.Response(401, json={"error": "expired"})
    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as http:
        vault = Vault()
        auth = DhanSession(DhanAccount(http, CLIENT, first), vault=vault)
        await auth.maintain(now)
        with pytest.raises(httpx.HTTPStatusError):
            await auth.maintain(now + timedelta(seconds=10))
        assert paths == ["/v2/fundlimit", "/v2/RenewToken", "/v2/fundlimit"]
        assert not auth.verified and not vault.saved
        assert auth.status(now)["state"] == "sign_in"


@pytest.mark.asyncio
@pytest.mark.parametrize("code,account,accepted", [(200, CLIENT, True), (400, CLIENT, False),
                                                  (200, "other", False), (503, CLIENT, False)])
async def test_private_connection_identity_check(monkeypatch, code, account, accepted):
    from dhan_connect import check

    def serve(request):
        assert request.url.path == "/v2/fundlimit" and request.method == "GET"
        return httpx.Response(code, json={"dhanClientId": account, "message": SECRET})

    client = httpx.AsyncClient(transport=httpx.MockTransport(serve))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client)
    result = await check(CLIENT, SECRET)
    assert (result is None) == accepted
    assert SECRET not in str(result)


@pytest.mark.asyncio
async def test_invalid_token_400_requests_sign_in_and_stops_retries():
    now = datetime(2026, 12, 14, 16, tzinfo=IST)
    calls = []
    def serve(request):
        calls.append(request.url.path)
        return httpx.Response(400, json={"errorCode": "DH-906", "errorMessage": "Invalid Token"})
    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as http:
        auth = DhanSession(DhanAccount(http, CLIENT, token(now + timedelta(hours=2))), vault=Vault())
        with pytest.raises(httpx.HTTPStatusError):
            await auth.maintain(now)
        assert auth.status(now)["state"] == "sign_in"
        with pytest.raises(ValueError):
            await auth.maintain(now + timedelta(minutes=6))
        assert calls == ["/v2/fundlimit"]


@pytest.mark.asyncio
@pytest.mark.parametrize("verified", [False, True])
async def test_renewal_without_client_field_requires_fresh_identity_check(verified):
    now = datetime(2026, 12, 14, 16, tzinfo=IST)
    old, new = token(now + timedelta(hours=2)), token(now + timedelta(hours=24))
    def serve(request):
        if request.url.path == "/v2/RenewToken":
            return httpx.Response(200, json={"accessToken": new})
        ok = request.headers["access-token"] == old or verified
        return httpx.Response(200, json={"dhanClientId": CLIENT if ok else "other"})
    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as http:
        vault = Vault()
        auth = DhanSession(DhanAccount(http, CLIENT, old), vault=vault)
        await auth.maintain(now)
        assert vault.saved == ([new] if verified else [])
        assert auth.verified == verified


@pytest.mark.asyncio
async def test_web_token_rotates_repeatedly_across_two_overnights():
    start = datetime(2026, 12, 13, 18, tzinfo=IST)
    clock = [start]
    current = [token(start + timedelta(hours=2))]
    def serve(request):
        assert request.headers["access-token"] == current[-1]
        if request.url.path == "/v2/fundlimit":
            return httpx.Response(200, json={"dhanClientId": CLIENT})
        current.append(token(clock[0] + timedelta(hours=24)))
        return httpx.Response(200, json={"dhanClientId": CLIENT, "accessToken": current[-1]})
    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as http:
        vault = Vault()
        auth = DhanSession(DhanAccount(http, CLIENT, current[0]), vault=vault)
        for i in range(49):
            clock[0] = start + timedelta(hours=i)
            await auth.maintain(clock[0])
            assert auth.expiry > clock[0]
        assert len(vault.saved) >= 3 and vault.saved == current[1:]
