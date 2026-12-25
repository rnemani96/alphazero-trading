import re

from fastapi.testclient import TestClient

from dashboard import backend
from src.event_bus.event_bus import Event, EventType


class FakeEventBus:
    def __init__(self):
        self.subscribers = {}

    def subscribe(self, event_type, callback):
        self.subscribers.setdefault(event_type, []).append(callback)

    def publish(self, event):
        for callback in self.subscribers.get(event.type, []):
            callback(event)


def test_root_serves_built_frontend_when_available():
    client = TestClient(backend.create_app())

    response = client.get("/")

    assert response.status_code == 200
    if backend._FRONTEND_INDEX.exists():
        expected = backend._FRONTEND_INDEX.read_text(encoding="utf-8")
        asset_paths = re.findall(r'(?:src|href)="(/assets/[^"]+)"', expected)
        assert asset_paths
        assert all(path in response.text for path in asset_paths)
        for path in asset_paths:
            assert client.get(path).status_code == 200
    else:
        assert "AlphaZero Capital" in response.text


def test_live_dashboard_cannot_mutate_local_positions(monkeypatch):
    monkeypatch.setenv("MODE", "LIVE")
    monkeypatch.delenv("DASHBOARD_SECRET", raising=False)
    client = TestClient(backend.create_app())

    response = client.post(
        "/api/command",
        json={"command": "force_sell", "symbol": "RELIANCE"},
    )

    assert response.status_code == 409
    assert "no broker order was sent" in response.json()["detail"]


def test_missing_evaluator_has_no_fabricated_performance():
    client = TestClient(backend.create_app())

    response = client.get("/evaluation/stats")

    assert response.status_code == 200
    assert response.json()["total_evaluated"] == 0
    assert response.json()["win_rate"] == 0


def test_health_endpoint_reports_system_status():
    client = TestClient(backend.create_app())

    response = client.get("/health")

    assert response.status_code == 200
    assert {"healthy", "cpu_pct", "ram_pct", "disk_pct"}.issubset(response.json())


def test_websocket_initial_snapshot_matches_dashboard_contract():
    client = TestClient(backend.create_app())

    with client.websocket_connect("/ws") as websocket:
        message = websocket.receive_json()

    assert {
        "system",
        "picks",
        "positions",
        "signals",
        "quotes",
        "indices",
        "evalStats",
        "agent_kpi",
        "apData",
    }.issubset(message)


def test_websocket_forwards_backend_events():
    event_bus = FakeEventBus()
    client = TestClient(backend.create_app(event_bus=event_bus))

    with client.websocket_connect("/ws") as websocket:
        websocket.receive_json()
        event_bus.publish(Event(
            type=EventType.SIGNAL_GENERATED,
            source_agent="TITAN",
            payload={"symbol": "RELIANCE", "signal": "BUY"},
        ))
        message = websocket.receive_json()

    assert message["type"] == "event"
    assert message["event"]["type"] == EventType.SIGNAL_GENERATED.value
    assert message["event"]["source_agent"] == "TITAN"
