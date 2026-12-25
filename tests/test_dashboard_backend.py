import re
from datetime import datetime

from fastapi.testclient import TestClient

from dashboard import backend
from src.event_bus.event_bus import Event, EventType
from src.risk import active_portfolio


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


def test_favicon_request_does_not_return_not_found():
    client = TestClient(backend.create_app())

    assert client.get("/favicon.ico").status_code == 204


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


def test_paper_dashboard_rejects_invalid_position_adjustments(monkeypatch):
    monkeypatch.delenv("MODE", raising=False)
    client = TestClient(backend.create_app())

    invalid_commands = [
        {"command": "set_qty", "symbol": "RELIANCE", "qty": 0},
        {"command": "set_qty", "symbol": "RELIANCE", "qty": -1},
        {"command": "set_qty", "symbol": "RELIANCE", "qty": 1.5},
        {"command": "set_qty", "symbol": "RELIANCE", "qty": True},
        {"command": "set_sl", "symbol": "RELIANCE", "sl": 0},
        {"command": "set_sl", "symbol": "RELIANCE", "sl": "NaN"},
        {"command": "set_sl", "symbol": "RELIANCE", "sl": "Infinity"},
    ]

    for command in invalid_commands:
        response = client.post("/api/command", json=command)
        assert response.status_code == 422


def test_paper_dashboard_rejects_stop_loss_on_wrong_side(monkeypatch, tmp_path):
    monkeypatch.delenv("MODE", raising=False)
    portfolio = active_portfolio.ActivePortfolio(path=str(tmp_path / "portfolio.json"))
    portfolio.open_position(
        "RELIANCE",
        entry_price=100,
        quantity=2,
        target=120,
        stop_loss=90,
    )
    monkeypatch.setattr(active_portfolio, "get_active_portfolio", lambda: portfolio)
    client = TestClient(backend.create_app())

    response = client.post(
        "/api/command",
        json={"command": "set_sl", "symbol": "RELIANCE", "sl": 101},
    )

    assert response.status_code == 422
    assert portfolio.positions["RELIANCE:SWING"]["stop_loss"] == 90


def test_missing_evaluator_has_no_fabricated_performance():
    client = TestClient(backend.create_app())

    response = client.get("/evaluation/stats")

    assert response.status_code == 200
    assert response.json()["total_evaluated"] == 0
    assert response.json()["win_rate"] == 0


def test_market_status_does_not_claim_open_without_holiday_calendar(monkeypatch):
    monkeypatch.setattr(backend, "is_market_open", lambda: True)
    monkeypatch.setattr(
        backend,
        "next_market_open",
        lambda: datetime(2026, 12, 28, 9, 15),
    )
    client = TestClient(backend.create_app())

    response = client.get("/api/status")

    assert response.status_code == 200
    status = response.json()
    assert status["market_open"] is None
    assert status["market_hours_active"] is True
    assert status["market_calendar_verified"] is False
    assert status["market_session_status"] == "UNVERIFIED"
    assert status["next_open"] is None
    assert status["next_open_estimate"] == "2026-12-28T09:15:00"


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
    assert message["system"]["status"] == "DASHBOARD_ONLY"
    assert message["system"]["engine_connected"] is False
    assert message["system"]["market_calendar_verified"] is False


def test_websocket_reports_attached_trading_engine():
    client = TestClient(backend.create_app(agents={"TITAN": object()}))

    with client.websocket_connect("/ws") as websocket:
        message = websocket.receive_json()

    assert message["system"]["status"] == "RUNNING"
    assert message["system"]["engine_connected"] is True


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
