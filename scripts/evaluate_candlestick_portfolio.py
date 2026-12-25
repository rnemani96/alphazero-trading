"""Portfolio-level chronological replay for the candlestick model.

This evaluates candidate signals even when the artifact is not paper-eligible.
It is a research simulation, not an order router or a live-trading approval.
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import re
import sys
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.train_candlestick_pattern_model import (  # noqa: E402
    DATA_DIR,
    MANIFEST_PATH,
    MODEL_PATH,
    SAMPLE_PATH,
    split_samples,
)

DEFAULT_REPORT = ROOT / "data" / "backtests" / "candlestick_portfolio_300k.json"
DEFAULT_TRADES = ROOT / "data" / "backtests" / "candlestick_portfolio_trades.csv"
ROUND_TRIP_COST = 0.003
ONE_WAY_COST = ROUND_TRIP_COST / 2
TEST_SPLIT = ("2023-01-01", "2027-01-01")
logger = logging.getLogger("CandlestickPortfolioReplay")


def _safe_symbol_file(symbol: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", symbol.upper())


def _load_price_map(symbols: Iterable[str]) -> Dict[str, pd.DataFrame]:
    price_dir = DATA_DIR / "prices"
    result: Dict[str, pd.DataFrame] = {}
    for symbol in symbols:
        path = price_dir / f"{_safe_symbol_file(symbol)}.csv"
        if not path.exists():
            raise FileNotFoundError(f"OHLCV history missing for {symbol}: {path}")
        frame = pd.read_csv(path, index_col="date", parse_dates=["date"])
        frame.columns = [str(column).lower() for column in frame.columns]
        required = ["open", "high", "low", "close", "volume"]
        missing = set(required) - set(frame.columns)
        if missing:
            raise ValueError(f"{symbol} OHLCV missing columns: {sorted(missing)}")
        frame = frame.loc[:, required].apply(pd.to_numeric, errors="coerce").dropna()
        frame.index = pd.to_datetime(frame.index).tz_localize(None).normalize()
        frame = frame.loc[~frame.index.duplicated(keep="last")].sort_index()
        result[symbol] = frame
    return result


def _portfolio_metrics(
    equity_curve: Sequence[Tuple[pd.Timestamp, float]],
    starting_capital: float,
) -> Dict[str, Any]:
    if not equity_curve:
        raise ValueError("Portfolio equity curve is empty")
    values = pd.Series(
        [value for _, value in equity_curve],
        index=pd.DatetimeIndex([date for date, _ in equity_curve]),
        dtype=float,
    )
    returns = values.pct_change().dropna()
    peaks = values.cummax()
    drawdowns = values / peaks - 1
    final_equity = float(values.iloc[-1])
    elapsed_years = max(len(values) / 252, 1 / 252)
    daily_vol = float(returns.std(ddof=1)) if len(returns) > 1 else 0.0
    return {
        "starting_capital": float(starting_capital),
        "ending_equity": final_equity,
        "net_profit": final_equity - starting_capital,
        "total_return": final_equity / starting_capital - 1,
        "cagr": (final_equity / starting_capital) ** (1 / elapsed_years) - 1,
        "max_drawdown": float(drawdowns.min()),
        "annualized_sharpe": (
            float(returns.mean() / daily_vol * math.sqrt(252))
            if daily_vol > 0 else None
        ),
        "trading_days": int(len(values)),
    }


def simulate_portfolio(
    candidates: pd.DataFrame,
    prices: Mapping[str, pd.DataFrame],
    starting_capital: float,
    threshold: float,
    max_positions: int = 5,
    max_position_fraction: float = 0.10,
    max_drawdown_fraction: float = 0.10,
    round_trip_cost: float = ROUND_TRIP_COST,
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """Replay next-open entries and fixed-horizon closes with cash constraints."""
    if not math.isfinite(starting_capital) or starting_capital <= 0:
        raise ValueError("starting_capital must be positive and finite")
    if max_positions < 1:
        raise ValueError("max_positions must be positive")
    if not 0 < max_position_fraction <= 1:
        raise ValueError("max_position_fraction must be in (0, 1]")
    if not 0 < max_drawdown_fraction < 1:
        raise ValueError("max_drawdown_fraction must be in (0, 1)")
    if not 0 <= round_trip_cost < 1:
        raise ValueError("round_trip_cost must be in [0, 1)")
    required = {"symbol", "signal_date", "entry_date", "exit_date", "probability"}
    missing = required - set(candidates.columns)
    if missing:
        raise ValueError(f"Candidate data missing columns: {sorted(missing)}")

    signals = candidates.loc[candidates["probability"] >= threshold].copy()
    for column in ("signal_date", "entry_date", "exit_date"):
        signals[column] = pd.to_datetime(signals[column]).dt.normalize()
    signals = signals.sort_values(["entry_date", "probability", "symbol"], ascending=[True, False, True])
    pending: Dict[pd.Timestamp, List[Dict[str, Any]]] = {}
    for row in signals.itertuples(index=False):
        pending.setdefault(row.entry_date, []).append({
            "symbol": str(row.symbol),
            "signal_date": row.signal_date,
            "entry_date": row.entry_date,
            "exit_date": row.exit_date,
            "probability": float(row.probability),
        })

    test_start, test_end = map(pd.Timestamp, TEST_SPLIT)
    all_dates = sorted({
        date
        for frame in prices.values()
        for date in frame.index
        if test_start <= date < test_end
    })
    if not all_dates:
        raise ValueError("No price bars found in the test interval")

    cash = float(starting_capital)
    positions: Dict[str, Dict[str, Any]] = {}
    trades: List[Dict[str, Any]] = []
    equity_curve: List[Tuple[pd.Timestamp, float]] = []
    peak_equity = starting_capital
    halted_for_drawdown = False
    skipped = {"halted": 0, "position_limit": 0, "already_open": 0, "insufficient_cash": 0}
    one_way_cost = round_trip_cost / 2

    for date in all_dates:
        day_candidates = sorted(
            pending.get(date, []),
            key=lambda item: (-item["probability"], item["symbol"]),
        )
        for candidate in day_candidates:
            symbol = candidate["symbol"]
            if halted_for_drawdown:
                skipped["halted"] += 1
                continue
            if symbol in positions:
                skipped["already_open"] += 1
                continue
            if len(positions) >= max_positions:
                skipped["position_limit"] += 1
                continue
            frame = prices.get(symbol)
            if frame is None or date not in frame.index:
                continue
            entry_price = float(frame.at[date, "open"])
            if not math.isfinite(entry_price) or entry_price <= 0:
                continue
            max_notional = min(
                starting_capital * max_position_fraction,
                cash,
            )
            quantity = min(
                math.floor(max_notional / entry_price),
                math.floor(cash / (entry_price * (1 + one_way_cost))),
            )
            if quantity <= 0:
                skipped["insufficient_cash"] += 1
                continue
            notional = quantity * entry_price
            entry_fee = notional * one_way_cost
            cash -= notional + entry_fee
            positions[symbol] = {
                **candidate,
                "quantity": quantity,
                "entry_price": entry_price,
                "entry_notional": notional,
                "entry_fee": entry_fee,
            }

        for symbol, position in list(positions.items()):
            if position["exit_date"] > date:
                continue
            frame = prices[symbol]
            if date not in frame.index:
                continue
            exit_price = float(frame.at[date, "close"])
            gross_pnl = (exit_price - position["entry_price"]) * position["quantity"]
            exit_fee = exit_price * position["quantity"] * one_way_cost
            net_pnl = gross_pnl - position["entry_fee"] - exit_fee
            cash += exit_price * position["quantity"] - exit_fee
            trades.append({
                "symbol": symbol,
                "signal_date": position["signal_date"].date().isoformat(),
                "entry_date": position["entry_date"].date().isoformat(),
                "exit_date": date.date().isoformat(),
                "probability": position["probability"],
                "quantity": position["quantity"],
                "entry_price": position["entry_price"],
                "exit_price": exit_price,
                "gross_pnl": gross_pnl,
                "fees": position["entry_fee"] + exit_fee,
                "net_pnl": net_pnl,
                "net_return_on_entry_notional": net_pnl / position["entry_notional"],
            })
            del positions[symbol]

        market_value = 0.0
        for symbol, position in positions.items():
            frame = prices[symbol]
            visible = frame.loc[:date, "close"]
            if not visible.empty:
                market_value += float(visible.iloc[-1]) * position["quantity"]
        equity = cash + market_value
        peak_equity = max(peak_equity, equity)
        drawdown = equity / peak_equity - 1
        if drawdown <= -max_drawdown_fraction:
            halted_for_drawdown = True
        equity_curve.append((date, equity))

    final_date = all_dates[-1]
    for symbol, position in list(positions.items()):
        frame = prices[symbol]
        final_close = float(frame.loc[:final_date, "close"].iloc[-1])
        gross_pnl = (final_close - position["entry_price"]) * position["quantity"]
        exit_fee = final_close * position["quantity"] * one_way_cost
        net_pnl = gross_pnl - position["entry_fee"] - exit_fee
        cash += final_close * position["quantity"] - exit_fee
        trades.append({
            "symbol": symbol,
            "signal_date": position["signal_date"].date().isoformat(),
            "entry_date": position["entry_date"].date().isoformat(),
            "exit_date": final_date.date().isoformat(),
            "probability": position["probability"],
            "quantity": position["quantity"],
            "entry_price": position["entry_price"],
            "exit_price": final_close,
            "gross_pnl": gross_pnl,
            "fees": position["entry_fee"] + exit_fee,
            "net_pnl": net_pnl,
            "net_return_on_entry_notional": net_pnl / position["entry_notional"],
            "forced_end_of_test_exit": True,
        })
    if positions:
        equity_curve[-1] = (final_date, cash)

    metrics = _portfolio_metrics(equity_curve, starting_capital)
    net_pnls = np.asarray([trade["net_pnl"] for trade in trades], dtype=float)
    metrics.update({
        "threshold": float(threshold),
        "candidate_signals": int(len(signals)),
        "executed_trades": int(len(trades)),
        "win_rate": float((net_pnls > 0).mean()) if len(net_pnls) else None,
        "profit_factor": (
            float(net_pnls[net_pnls > 0].sum() / abs(net_pnls[net_pnls < 0].sum()))
            if (net_pnls < 0).any() else None
        ),
        "total_fees": float(sum(trade["fees"] for trade in trades)),
        "max_positions": int(max_positions),
        "max_position_fraction": float(max_position_fraction),
        "max_drawdown_halt_triggered": bool(halted_for_drawdown),
        "skipped_candidates": skipped,
    })
    return metrics, trades


def benchmark_buy_and_hold(
    frame: pd.DataFrame,
    starting_capital: float,
    round_trip_cost: float = ROUND_TRIP_COST,
) -> Dict[str, Any]:
    start, end = map(pd.Timestamp, TEST_SPLIT)
    period = frame.loc[(frame.index >= start) & (frame.index < end)]
    if len(period) < 2:
        raise ValueError("Insufficient NIFTYBEES bars for test-period benchmark")
    entry_price = float(period["open"].iloc[0])
    exit_price = float(period["close"].iloc[-1])
    one_way_cost = round_trip_cost / 2
    quantity = math.floor(starting_capital / (entry_price * (1 + one_way_cost)))
    entry_fee = quantity * entry_price * one_way_cost
    exit_fee = quantity * exit_price * one_way_cost
    final_equity = (
        starting_capital
        - quantity * entry_price
        - entry_fee
        + quantity * exit_price
        - exit_fee
    )
    return {
        "starting_capital": float(starting_capital),
        "ending_equity": float(final_equity),
        "net_profit": float(final_equity - starting_capital),
        "total_return": float(final_equity / starting_capital - 1),
        "entry_date": period.index[0].date().isoformat(),
        "exit_date": period.index[-1].date().isoformat(),
        "quantity": int(quantity),
        "round_trip_cost": float(round_trip_cost),
    }


def run_evaluation(
    starting_capital: float = 300_000,
    max_positions: int = 5,
    max_position_fraction: float = 0.10,
    max_drawdown_fraction: float = 0.10,
) -> Dict[str, Any]:
    if not SAMPLE_PATH.exists():
        raise FileNotFoundError(
            f"Labeled samples missing: {SAMPLE_PATH}. Train/evaluate the model first."
        )
    if not MODEL_PATH.exists():
        raise FileNotFoundError(f"Model artifact missing: {MODEL_PATH}")
    import joblib

    samples = pd.read_csv(
        SAMPLE_PATH,
        compression="gzip",
        parse_dates=["signal_date", "entry_date", "exit_date"],
    )
    test = split_samples(samples, "test")
    artifact = joblib.load(MODEL_PATH)
    variants = artifact.get("research_variants") or {
        "pattern_plus_context": {
            "model": artifact["model"],
            "feature_names": artifact["feature_names"],
            "threshold": artifact["threshold"],
        }
    }
    symbols = list(dict.fromkeys(test["symbol"].tolist() + ["NIFTYBEES"]))
    prices = _load_price_map(symbols)
    portfolio_by_variant: Dict[str, Any] = {}
    all_trades: List[Dict[str, Any]] = []
    for name, variant in variants.items():
        probabilities = variant["model"].predict_proba(
            test.loc[:, variant["feature_names"]]
        )[:, 1]
        candidates = test[
            ["symbol", "signal_date", "entry_date", "exit_date"]
        ].copy()
        candidates["probability"] = probabilities
        metrics, trades = simulate_portfolio(
            candidates,
            prices,
            starting_capital,
            float(variant["threshold"]),
            max_positions=max_positions,
            max_position_fraction=max_position_fraction,
            max_drawdown_fraction=max_drawdown_fraction,
        )
        metrics["selected_hyperparameters"] = variant.get(
            "selected_hyperparameters"
        )
        portfolio_by_variant[name] = metrics
        all_trades.extend(
            [{"model_variant": name, **trade} for trade in trades]
        )
    benchmark = benchmark_buy_and_hold(
        prices["NIFTYBEES"], starting_capital
    )
    return {
        "starting_capital": float(starting_capital),
        "test_period": list(TEST_SPLIT),
        "portfolio_by_variant": portfolio_by_variant,
        "portfolio": portfolio_by_variant.get("pattern_plus_context"),
        "niftybees_buy_and_hold": benchmark,
        "model_paper_eligible": bool(artifact.get("paper_eligible", False)),
        "simulation_ignores_paper_eligibility": True,
        "warnings": [
            "This is a fixed-horizon daily portfolio replay, not live execution.",
            "The 2023-2026 interval was previously examined and is not a pristine holdout.",
            "Current-constituent selection has survivorship bias.",
            "Taxes, market impact, liquidity limits, and exchange holidays are not modeled.",
            "Candidate signals are evaluated here even though the model is not approved for paper or live orders.",
        ],
    }, all_trades


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--capital", type=float, default=300_000, help="Starting cash in INR")
    parser.add_argument("--max-positions", type=int, default=5)
    parser.add_argument("--max-position-fraction", type=float, default=0.10)
    parser.add_argument("--max-drawdown-fraction", type=float, default=0.10)
    parser.add_argument("--report", type=Path, default=DEFAULT_REPORT)
    parser.add_argument("--trades", type=Path, default=DEFAULT_TRADES)
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    report, trades = run_evaluation(
        args.capital,
        args.max_positions,
        args.max_position_fraction,
        args.max_drawdown_fraction,
    )
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.trades.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report, indent=2, allow_nan=False), encoding="utf-8")
    pd.DataFrame(trades).to_csv(args.trades, index=False)
    for variant, metrics in report["portfolio_by_variant"].items():
        logger.info(
            "%s: end INR %s (net INR %s), %d trades",
            variant,
            f"{metrics['ending_equity']:,.0f}",
            f"{metrics['net_profit']:+,.0f}",
            metrics["executed_trades"],
        )
    logger.info(
        "NIFTYBEES buy-and-hold: end INR %s",
        f"{report['niftybees_buy_and_hold']['ending_equity']:,.0f}",
    )
    logger.info("Saved portfolio report and trades: %s, %s", args.report, args.trades)


if __name__ == "__main__":
    main()
