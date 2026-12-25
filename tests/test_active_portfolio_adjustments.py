import math

import pytest

from src.risk.active_portfolio import ActivePortfolio


def make_portfolio(path, direction="BUY"):
    portfolio = ActivePortfolio(path=str(path))
    portfolio.open_position(
        "RELIANCE",
        entry_price=100,
        quantity=5,
        target=120 if direction == "BUY" else 80,
        stop_loss=90 if direction == "BUY" else 110,
        strategy="test",
        direction=direction,
    )
    return portfolio


@pytest.mark.parametrize("quantity", [0, -1, True, 1.5])
def test_open_position_rejects_invalid_quantity(tmp_path, quantity):
    portfolio = ActivePortfolio(path=str(tmp_path / "portfolio.json"))

    with pytest.raises(ValueError, match="positive integer"):
        portfolio.open_position("RELIANCE", 100, quantity)

    assert portfolio.positions == {}


@pytest.mark.parametrize("price", [0, -1, math.nan, math.inf])
def test_open_position_rejects_invalid_entry_prices(tmp_path, price):
    portfolio = ActivePortfolio(path=str(tmp_path / "portfolio.json"))

    with pytest.raises(ValueError, match="Entry price"):
        portfolio.open_position("RELIANCE", price, 1)

    assert portfolio.positions == {}


def test_open_position_normalizes_short_direction_and_checks_brackets(tmp_path):
    portfolio = ActivePortfolio(path=str(tmp_path / "portfolio.json"))

    with pytest.raises(ValueError, match="SELL positions require"):
        portfolio.open_position(
            "RELIANCE", 100, 1, target=120, stop_loss=110, direction="SHORT"
        )

    position = portfolio.open_position("RELIANCE", 100, 1, direction="SHORT")

    assert position["direction"] == "SELL"
    assert position["target"] < position["entry_price"] < position["stop_loss"]


@pytest.mark.parametrize("quantity", [0, -1, True, 1.5])
def test_adjust_quantity_rejects_non_positive_or_non_integer_values(tmp_path, quantity):
    portfolio = make_portfolio(tmp_path / "portfolio.json")

    with pytest.raises(ValueError, match="positive integer"):
        portfolio.adjust_quantity("RELIANCE", quantity)

    assert portfolio.positions["RELIANCE:SWING"]["quantity"] == 5


@pytest.mark.parametrize("stop_loss", [0, -1, math.nan, math.inf, -math.inf])
def test_adjust_stop_loss_rejects_non_finite_or_non_positive_prices(tmp_path, stop_loss):
    portfolio = make_portfolio(tmp_path / "portfolio.json")

    with pytest.raises(ValueError, match="finite positive price"):
        portfolio.adjust_stop_loss("RELIANCE", stop_loss)

    assert portfolio.positions["RELIANCE:SWING"]["stop_loss"] == 90


def test_adjustment_accepts_valid_values(tmp_path):
    portfolio = make_portfolio(tmp_path / "portfolio.json")
    portfolio.positions["RELIANCE:SWING"]["current_price"] = 110

    portfolio.adjust_quantity("RELIANCE", 3)
    portfolio.adjust_stop_loss("RELIANCE", 95)

    position = portfolio.positions["RELIANCE:SWING"]
    assert position["quantity"] == 3
    assert position["stop_loss"] == 95
    assert position["unrealised_pnl"] == 30


def test_short_adjustments_keep_pnl_and_stop_distance_directional(tmp_path):
    portfolio = make_portfolio(tmp_path / "portfolio.json", direction="SELL")
    portfolio.positions["RELIANCE:SWING"]["current_price"] = 95

    portfolio.adjust_quantity("RELIANCE", 3)
    portfolio.adjust_stop_loss("RELIANCE", 105)

    position = portfolio.positions["RELIANCE:SWING"]
    assert position["unrealised_pnl"] == 15
    assert position["pnl_pct"] == 5
    assert position["sl_pct"] == 5


def test_short_summary_does_not_mark_every_position_near_target_or_stop(tmp_path):
    portfolio = make_portfolio(tmp_path / "portfolio.json", direction="SELL")
    position = portfolio.positions["RELIANCE:SWING"]
    position["target"] = 90

    position["current_price"] = 95
    summary = portfolio.get_summary()
    assert summary["near_target"] == []
    assert summary["near_sl"] == []

    position["current_price"] = 91
    summary = portfolio.get_summary()
    assert summary["near_target"] == ["RELIANCE"]
    assert summary["near_sl"] == []


@pytest.mark.parametrize(
    ("direction", "current_price", "stop_loss"),
    [("BUY", 100, 100), ("BUY", 100, 101), ("SELL", 100, 100), ("SELL", 100, 99)],
)
def test_adjust_stop_loss_rejects_price_on_wrong_side(
    tmp_path, direction, current_price, stop_loss
):
    portfolio = make_portfolio(tmp_path / "portfolio.json", direction=direction)
    portfolio.positions["RELIANCE:SWING"]["current_price"] = current_price

    with pytest.raises(ValueError, match="risk side"):
        portfolio.adjust_stop_loss("RELIANCE", stop_loss)
