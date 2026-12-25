import math

import pytest

from src.execution.paper_executor import PaperExecutor


@pytest.fixture
def executor():
    return PaperExecutor({"INITIAL_CAPITAL": 100_000})


@pytest.mark.parametrize(
    "signal",
    [
        {"symbol": "RELIANCE", "action": "BUY", "quantity": 0, "price": 100},
        {"symbol": "RELIANCE", "action": "BUY", "quantity": -1, "price": 100},
        {"symbol": "RELIANCE", "action": "BUY", "quantity": 1.5, "price": 100},
        {"symbol": "RELIANCE", "action": "HOLD", "quantity": 1, "price": 100},
        {"symbol": "RELIANCE", "action": "BUY", "quantity": 1, "price": math.nan},
    ],
)
def test_invalid_paper_orders_are_rejected_without_position(executor, signal):
    result = executor.execute_trade(signal)

    assert result["success"] is False
    assert executor.get_positions() == {}


def test_sell_order_gets_directional_brackets_and_short_pnl(executor):
    result = executor.execute_trade({
        "symbol": "RELIANCE",
        "action": "SELL",
        "quantity": 2,
        "price": 100,
        "atr": 2,
    })

    assert result["success"] is True
    position = executor.get_positions()["RELIANCE"]
    assert position["target"] < position["entry_price"] < position["stop_loss"]

    executor.update_prices({"RELIANCE": position["entry_price"] - 1})
    position = executor.get_positions()["RELIANCE"]
    assert position["unrealised_pnl"] == 2


def test_duplicate_position_does_not_replace_existing_paper_trade(executor):
    first = executor.execute_trade({
        "symbol": "RELIANCE",
        "action": "BUY",
        "quantity": 2,
        "price": 100,
    })

    second = executor.execute_trade({
        "symbol": "RELIANCE",
        "action": "SELL",
        "quantity": 3,
        "price": 100,
    })

    assert first["success"] is True
    assert second["success"] is False
    assert executor.get_positions()["RELIANCE"]["quantity"] == 2


def test_invalid_quote_does_not_overwrite_last_valid_cached_price(executor):
    executor.update_prices({"RELIANCE": 100})

    executor.update_prices({"RELIANCE": math.nan})

    assert executor._prices["RELIANCE"] == 100
