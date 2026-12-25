from unittest.mock import Mock

import requests

from src.mercury import OpenAlgoExecutor, OrderResult


def response_with(data):
    response = Mock()
    response.json.return_value = data
    response.raise_for_status.return_value = None
    return response


def test_order_acceptance_without_fill_is_pending_and_not_retried(monkeypatch):
    post = Mock(return_value=response_with({"status": "success", "orderid": "123"}))
    monkeypatch.setattr(requests, "post", post)
    executor = OpenAlgoExecutor()

    result = executor.place_order("RELIANCE", "BUY", 3, 100)
    blocked = executor.place_order("TCS", "BUY", 3, 100)

    assert result.status == "PENDING"
    assert result.qty == 0
    assert result.filled_price == 0
    assert blocked.status == "UNKNOWN"
    assert post.call_count == 1


def test_partial_fill_uses_broker_quantity_and_price(monkeypatch):
    monkeypatch.setattr(
        requests,
        "post",
        Mock(return_value=response_with({
            "status": "success",
            "orderid": "123",
            "qty_filled": 2,
            "fill_price": 101.5,
        })),
    )
    executor = OpenAlgoExecutor()

    result = executor.execute_trade({
        "symbol": "RELIANCE",
        "action": "BUY",
        "quantity": 5,
        "price": 100,
    })

    assert result["success"] is False
    assert result["status"] == "PARTIAL"
    assert result["quantity"] == 2
    assert result["fill_price"] == 101.5
    blocked = executor.place_order("TCS", "BUY", 1, 100)
    assert blocked.status == "UNKNOWN"


def test_network_timeout_is_unknown_and_never_resent(monkeypatch):
    post = Mock(side_effect=requests.Timeout("response timed out"))
    monkeypatch.setattr(requests, "post", post)
    executor = OpenAlgoExecutor()

    result = executor.place_order("TCS", "SELL", 1, 100)
    blocked = executor.place_order("RELIANCE", "SELL", 1, 100)

    assert result.status == "UNKNOWN"
    assert blocked.status == "UNKNOWN"
    assert post.call_count == 1


def test_patient_limit_order_never_falls_back_to_market(monkeypatch):
    post = Mock(return_value=response_with({"status": "success", "orderid": "123"}))
    monkeypatch.setattr(requests, "post", post)
    executor = OpenAlgoExecutor()

    result = executor.execute_with_patience("TCS", "BUY", 1, 100, wait_seconds=0)

    assert result.status == "PENDING"
    assert post.call_count == 1
    assert post.call_args.kwargs["json"]["ordertype"] == "LIMIT"


def test_short_close_uses_buy_and_calculates_directional_pnl(monkeypatch):
    executor = OpenAlgoExecutor()
    placed = {}

    def place_order(symbol, direction, qty, price, order_type="MARKET", product="MIS"):
        placed["direction"] = direction
        return OrderResult(
            order_id="123",
            symbol=symbol,
            direction=direction,
            qty=qty,
            entry_price=price,
            filled_price=90,
            status="FILLED",
            mode="LIVE",
        )

    monkeypatch.setattr(executor, "place_order", place_order)

    result = executor.close_position({
        "symbol": "TCS",
        "direction": "SELL",
        "quantity": 2,
        "entry_price": 100,
    })

    assert placed["direction"] == "BUY"
    assert result["pnl"] == 20


def test_partial_close_reports_only_confirmed_quantity(monkeypatch):
    executor = OpenAlgoExecutor()
    monkeypatch.setattr(
        executor,
        "place_order",
        lambda *args, **kwargs: OrderResult(
            order_id="123",
            symbol="TCS",
            direction="BUY",
            qty=1,
            entry_price=0,
            filled_price=90,
            status="PARTIAL",
            mode="LIVE",
        ),
    )

    result = executor.close_position({
        "symbol": "TCS",
        "direction": "SELL",
        "quantity": 2,
        "entry_price": 100,
    })

    assert result["success"] is False
    assert result["quantity"] == 1
    assert result["pnl"] == 10
