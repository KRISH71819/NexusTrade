from fastapi.testclient import TestClient
from nexus_next.api import create_app
from nexus_next.settings import Settings
from nexus_next.store import SQLiteStore


def test_private_dashboard_and_default_paper(tmp_path):
    store = SQLiteStore(tmp_path / "test.db")
    with TestClient(
        create_app(
            Settings(token="operator-test", monitor_token="watcher", scheduler=False),
            store=store,
        )
    ) as c:
        assert c.get("/ping").json() == {"ok": True}
        assert c.get("/api/dashboard").status_code == 401
        monitor = {"X-Nexus-Monitor-Token": "watcher"}
        assert c.get("/ops/heartbeat").status_code == 401
        health = c.get("/ops/heartbeat", headers=monitor).json()
        assert health["storage"] == "connected" and "account" not in health
        assert c.get("/api/dashboard", headers=monitor).status_code == 401
        h = {"Authorization": "Bearer operator-test"}
        response = c.get("/api/dashboard", headers=h).json()
        assert response["mode"] == "paper" and response["state"]["initial"] == 100000000
        assert c.post("/api/risk/rearm", headers=h).status_code == 409
        assert (
            c.post("/api/trading/mode", headers=h, json={"mode": "live"}).status_code
            == 409
        )
        assert (
            c.post("/api/control", headers=h, json={"state": "stopped"}).json()[
                "control"
            ]
            == "stopped"
        )
        assert (
            c.post(
                "/api/research/filing",
                headers=h,
                json={
                    "page": 1,
                    "text": "a correction",
                    "cleared_for_processing": False,
                },
            ).status_code
            == 422
        )
