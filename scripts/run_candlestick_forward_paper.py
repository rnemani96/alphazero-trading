"""Run a persistent 90-day, daily-bar shadow paper test.

The frozen research model is compared with a separately refitted challenger.
Both books are simulated only; this script never submits broker orders.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import math
import os
import sys
import time
from datetime import datetime, time as day_time, timedelta
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.agents.candlestick_pattern_model import (  # noqa: E402
    ALL_FEATURES,
    build_labeled_samples,
    build_pattern_features,
)
from scripts.live_candlestick_paper_check import completed_daily_bars  # noqa: E402

MODEL_PATH = ROOT / "models" / "candlestick_pattern_model.joblib"
STATE_PATH = ROOT / "data" / "paper" / "candlestick_forward_paper_state.json"
BENCHMARK = "NIFTYBEES"
INDIA = ZoneInfo("Asia/Kolkata")
ROUND_TRIP_COST = 0.003
ONE_WAY_COST = ROUND_TRIP_COST / 2
MAX_POSITIONS = 5
MAX_POSITION_FRACTION = 0.10
MAX_DRAWDOWN_FRACTION = 0.10
HOLDING_SESSIONS = 5
MIN_CHALLENGER_SAMPLES = 500
POLL_TIME = day_time(16, 0)
logger = logging.getLogger("CandlestickForwardPaper")


def _normalize_daily(frame: pd.DataFrame, symbol: str) -> pd.DataFrame:
    data = frame.copy()
    data.columns = [str(column).lower() for column in data.columns]
    required = ("open", "high", "low", "close", "volume")
    missing = set(required) - set(data.columns)
    if missing:
        raise ValueError(f"{symbol} OHLCV missing columns: {sorted(missing)}")
    data = data.loc[:, list(required)]
    data.index = pd.to_datetime(data.index, errors="coerce")
    if data.index.tz is not None:
        data.index = data.index.tz_convert(INDIA).tz_localize(None)
    data.index = data.index.normalize()
    data = data.loc[~data.index.isna()].sort_index()
    data = data.loc[~data.index.duplicated(keep="last")]
    data = data.apply(pd.to_numeric, errors="coerce")
    data = data.dropna(subset=list(required))
    if data.empty:
        raise ValueError(f"{symbol} has no complete daily bars")
    return data


def download_market_history(symbols: Sequence[str]) -> Dict[str, pd.DataFrame]:
    """Fetch one batched adjusted daily history for test symbols and benchmark."""
    import yfinance as yf

    instruments = list(dict.fromkeys([*symbols, BENCHMARK]))
    yahoo_tickers = {
        symbol: symbol if symbol.startswith("^") or symbol.endswith(".NS") else f"{symbol}.NS"
        for symbol in instruments
    }
    end_date = (datetime.now(INDIA).date() + timedelta(days=1)).isoformat()
    response = yf.download(
        list(yahoo_tickers.values()),
        start="2010-01-01",
        end=end_date,
        interval="1d",
        auto_adjust=True,
        group_by="ticker",
        progress=False,
        threads=True,
        timeout=30,
    )
    if response is None or response.empty:
        raise RuntimeError("Yahoo Finance returned no daily market history")

    result: Dict[str, pd.DataFrame] = {}
    for symbol, ticker in yahoo_tickers.items():
        frame = response
        if isinstance(response.columns, pd.MultiIndex):
            ticker_level = next(
                (
                    level for level in range(response.columns.nlevels)
                    if ticker in response.columns.get_level_values(level)
                ),
                None,
            )
            if ticker_level is None:
                raise RuntimeError(f"Yahoo Finance batch omitted {ticker}")
            frame = response.xs(ticker, axis=1, level=ticker_level, drop_level=True)
            if isinstance(frame.columns, pd.MultiIndex):
                frame.columns = frame.columns.get_level_values(-1)
        result[symbol] = _normalize_daily(frame, symbol)
    return result


def new_paper_book(capital: float) -> Dict[str, Any]:
    return {
        "starting_capital": float(capital),
        "cash": float(capital),
        "positions": {},
        "pending_entries": [],
        "closed_trades": [],
        "equity_curve": [],
        "peak_equity": float(capital),
        "halted_for_drawdown": False,
        "skipped": {"drawdown_halt": 0, "position_limit": 0, "already_open": 0, "no_cash": 0},
    }


def schedule_candidate(book: Dict[str, Any], candidate: Dict[str, Any]) -> None:
    if candidate["probability"] >= candidate["threshold"]:
        book["pending_entries"].append(dict(candidate))


def _entry_fill(
    book: Dict[str, Any],
    candidate: Dict[str, Any],
    entry_date: pd.Timestamp,
    open_price: float,
) -> None:
    symbol = candidate["symbol"]
    if book["halted_for_drawdown"]:
        book["skipped"]["drawdown_halt"] += 1
        return
    if symbol in book["positions"]:
        book["skipped"]["already_open"] += 1
        return
    if len(book["positions"]) >= MAX_POSITIONS:
        book["skipped"]["position_limit"] += 1
        return
    if not math.isfinite(open_price) or open_price <= 0:
        return

    max_notional = min(
        book["starting_capital"] * MAX_POSITION_FRACTION,
        book["cash"],
    )
    quantity = min(
        math.floor(max_notional / open_price),
        math.floor(book["cash"] / (open_price * (1 + ONE_WAY_COST))),
    )
    if quantity <= 0:
        book["skipped"]["no_cash"] += 1
        return
    notional = quantity * open_price
    entry_fee = notional * ONE_WAY_COST
    book["cash"] -= notional + entry_fee
    book["positions"][symbol] = {
        "symbol": symbol,
        "signal_date": candidate["signal_date"],
        "entry_date": entry_date.date().isoformat(),
        "probability": float(candidate["probability"]),
        "threshold": float(candidate["threshold"]),
        "quantity": int(quantity),
        "entry_price": float(open_price),
        "entry_notional": float(notional),
        "entry_fee": float(entry_fee),
        "bars_held": 0,
    }


def process_paper_session(
    book: Dict[str, Any],
    date: pd.Timestamp,
    daily_bars: Mapping[str, pd.DataFrame],
) -> None:
    """Fill yesterday's intents at today's open, then manage close/mark-to-market."""
    pending = sorted(
        book["pending_entries"],
        key=lambda item: (-float(item["probability"]), item["symbol"]),
    )
    unfilled = []
    for candidate in pending:
        if date <= pd.Timestamp(candidate["signal_date"]):
            unfilled.append(candidate)
            continue
        frame = daily_bars.get(candidate["symbol"])
        if frame is None or date not in frame.index:
            unfilled.append(candidate)
            continue
        _entry_fill(book, candidate, date, float(frame.at[date, "open"]))
    book["pending_entries"] = unfilled

    for symbol, position in list(book["positions"].items()):
        frame = daily_bars.get(symbol)
        if frame is None or date not in frame.index:
            continue
        position["bars_held"] += 1
        if position["bars_held"] < HOLDING_SESSIONS:
            continue
        exit_price = float(frame.at[date, "close"])
        quantity = int(position["quantity"])
        exit_fee = exit_price * quantity * ONE_WAY_COST
        gross_pnl = (exit_price - position["entry_price"]) * quantity
        net_pnl = gross_pnl - position["entry_fee"] - exit_fee
        book["cash"] += exit_price * quantity - exit_fee
        book["closed_trades"].append({
            **position,
            "exit_date": date.date().isoformat(),
            "exit_price": exit_price,
            "exit_fee": exit_fee,
            "gross_pnl": gross_pnl,
            "net_pnl": net_pnl,
        })
        del book["positions"][symbol]

    market_value = 0.0
    for symbol, position in book["positions"].items():
        frame = daily_bars[symbol].loc[:date, "close"]
        if not frame.empty:
            market_value += float(frame.iloc[-1]) * int(position["quantity"])
    equity = float(book["cash"] + market_value)
    book["peak_equity"] = max(float(book["peak_equity"]), equity)
    drawdown = equity / book["peak_equity"] - 1
    if drawdown <= -MAX_DRAWDOWN_FRACTION:
        book["halted_for_drawdown"] = True
    book["equity_curve"].append({
        "date": date.date().isoformat(),
        "cash": float(book["cash"]),
        "market_value": float(market_value),
        "equity": equity,
        "drawdown": float(drawdown),
    })


def matured_training_rows(
    samples: pd.DataFrame,
    signal_date: pd.Timestamp,
) -> pd.DataFrame:
    """Only use labels whose entire five-session outcome predates this signal."""
    return samples.loc[
        (samples["signal_date"] < signal_date)
        & (samples["exit_date"] < signal_date)
    ].dropna(subset=list(ALL_FEATURES) + ["target"])


def fit_challenger(
    samples: pd.DataFrame,
    signal_date: pd.Timestamp,
    feature_names: Sequence[str],
    parameters: Mapping[str, Any],
) -> Tuple[Optional[Any], pd.DataFrame]:
    from sklearn.ensemble import HistGradientBoostingClassifier

    matured = matured_training_rows(samples, signal_date)
    if len(matured) < MIN_CHALLENGER_SAMPLES or matured["target"].nunique() != 2:
        return None, matured
    model = HistGradientBoostingClassifier(
        learning_rate=float(parameters["learning_rate"]),
        max_iter=120,
        max_leaf_nodes=int(parameters["max_leaf_nodes"]),
        min_samples_leaf=100,
        l2_regularization=1.0,
        early_stopping=False,
        random_state=20261225,
    )
    model.fit(
        matured.loc[:, list(feature_names)],
        matured["target"].to_numpy(dtype=np.int8),
    )
    return model, matured


def _prepare_model_inputs(
    symbols: Sequence[str],
    completed: Mapping[str, pd.DataFrame],
) -> Tuple[pd.DataFrame, Dict[str, pd.DataFrame]]:
    sample_frames = []
    feature_frames = {}
    for symbol in symbols:
        prices = completed[symbol]
        labeled = build_labeled_samples(
            prices,
            horizon=5,
            round_trip_cost=ROUND_TRIP_COST,
        )
        labeled.insert(0, "symbol", symbol)
        labeled.insert(1, "signal_date", labeled.index)
        sample_frames.append(labeled.reset_index(drop=True))
        feature_frames[symbol] = build_pattern_features(prices)
    if not sample_frames:
        raise ValueError("No paper-universe histories are available for model fitting")
    return pd.concat(sample_frames, ignore_index=True), feature_frames


def _record_signals_for_date(
    state: Dict[str, Any],
    date: pd.Timestamp,
    symbols: Sequence[str],
    samples: pd.DataFrame,
    feature_frames: Mapping[str, pd.DataFrame],
    artifact: Mapping[str, Any],
    feature_names: Sequence[str],
    parameters: Mapping[str, Any],
) -> None:
    threshold = float(state["threshold"])
    challenger, matured = fit_challenger(
        samples,
        date,
        feature_names,
        parameters,
    )
    matured_through = (
        matured["exit_date"].max().date().isoformat()
        if not matured.empty else None
    )
    state["challenger_updates"].append({
        "signal_date": date.date().isoformat(),
        "matured_samples": int(len(matured)),
        "matured_through": matured_through,
        "trained": challenger is not None,
        "features_used": list(feature_names),
    })

    for symbol in symbols:
        features = feature_frames[symbol]
        if date not in features.index:
            continue
        row = features.loc[[date], list(feature_names)].replace(
            [np.inf, -np.inf], np.nan
        )
        if row.isna().to_numpy().any():
            continue
        frozen_probability = float(artifact["model"].predict_proba(row)[0, 1])
        challenger_probability = (
            float(challenger.predict_proba(row)[0, 1])
            if challenger is not None else None
        )
        atr14_pct = float(features.at[date, "atr14_pct"])
        frozen_candidate = frozen_probability >= threshold
        challenger_candidate = (
            challenger_probability is not None
            and challenger_probability >= threshold
        )
        state["decisions"].append({
            "date": date.date().isoformat(),
            "symbol": symbol,
            "frozen_probability": frozen_probability,
            "frozen_candidate": frozen_candidate,
            "challenger_probability": challenger_probability,
            "challenger_candidate": challenger_candidate,
            "threshold": threshold,
            "atr14_pct": atr14_pct,
        })
        if frozen_candidate:
            schedule_candidate(state["books"]["frozen_model"], {
                "symbol": symbol,
                "signal_date": date.date().isoformat(),
                "probability": frozen_probability,
                "threshold": threshold,
                "atr14_pct": atr14_pct,
            })
        if challenger_candidate:
            schedule_candidate(state["books"]["online_challenger"], {
                "symbol": symbol,
                "signal_date": date.date().isoformat(),
                "probability": challenger_probability,
                "threshold": threshold,
                "atr14_pct": atr14_pct,
            })


def _portfolio_value(book: Dict[str, Any]) -> float:
    if not book["equity_curve"]:
        return float(book["starting_capital"])
    return float(book["equity_curve"][-1]["equity"])


def _liquidate_book(
    book: Dict[str, Any],
    date: pd.Timestamp,
    daily_bars: Mapping[str, pd.DataFrame],
) -> None:
    for symbol, position in list(book["positions"].items()):
        frame = daily_bars.get(symbol)
        if frame is None:
            continue
        visible = frame.loc[:date, "close"]
        if visible.empty:
            continue
        exit_price = float(visible.iloc[-1])
        quantity = int(position["quantity"])
        exit_fee = exit_price * quantity * ONE_WAY_COST
        gross_pnl = (exit_price - position["entry_price"]) * quantity
        net_pnl = gross_pnl - position["entry_fee"] - exit_fee
        book["cash"] += exit_price * quantity - exit_fee
        book["closed_trades"].append({
            **position,
            "exit_date": visible.index[-1].date().isoformat(),
            "exit_price": exit_price,
            "exit_fee": exit_fee,
            "gross_pnl": gross_pnl,
            "net_pnl": net_pnl,
            "forced_end_of_test_exit": True,
        })
        del book["positions"][symbol]
    book["pending_entries"] = []
    if book["equity_curve"]:
        book["equity_curve"][-1]["cash"] = float(book["cash"])
        book["equity_curve"][-1]["market_value"] = 0.0
        book["equity_curve"][-1]["equity"] = float(book["cash"])


def _liquidate_benchmark(
    benchmark: Dict[str, Any],
    date: pd.Timestamp,
    frame: pd.DataFrame,
) -> None:
    visible = frame.loc[:date, "close"]
    if benchmark["quantity"] == 0 or visible.empty:
        return
    exit_price = float(visible.iloc[-1])
    exit_fee = exit_price * benchmark["quantity"] * ONE_WAY_COST
    benchmark["cash"] += exit_price * benchmark["quantity"] - exit_fee
    benchmark["quantity"] = 0
    benchmark["equity_curve"].append({
        "date": visible.index[-1].date().isoformat(),
        "equity": float(benchmark["cash"]),
    })


def _update_benchmark(
    benchmark: Dict[str, Any],
    date: pd.Timestamp,
    frame: pd.DataFrame,
) -> None:
    if date not in frame.index:
        return
    if benchmark["quantity"] == 0:
        open_price = float(frame.at[date, "open"])
        quantity = math.floor(
            benchmark["cash"] / (open_price * (1 + ONE_WAY_COST))
        )
        if quantity > 0:
            notional = quantity * open_price
            entry_fee = notional * ONE_WAY_COST
            benchmark["cash"] -= notional + entry_fee
            benchmark["quantity"] = int(quantity)
            benchmark["entry_price"] = open_price
            benchmark["entry_date"] = date.date().isoformat()
            benchmark["entry_fee"] = entry_fee
    close_price = float(frame.at[date, "close"])
    benchmark["equity_curve"].append({
        "date": date.date().isoformat(),
        "equity": float(benchmark["cash"] + benchmark["quantity"] * close_price),
    })


def _new_state(
    symbols: Sequence[str],
    latest_date: pd.Timestamp,
    capital: float,
    run_days: int,
    now: datetime,
    artifact: Mapping[str, Any],
) -> Dict[str, Any]:
    return {
        "version": 1,
        "status": "active",
        "created_at_ist": now.isoformat(),
        "run_days": int(run_days),
        "paper_start_after": latest_date.date().isoformat(),
        "end_date": (now.date() + timedelta(days=run_days)).isoformat(),
        "last_processed_date": latest_date.date().isoformat(),
        "symbols": list(symbols),
        "starting_capital_inr": float(capital),
        "frozen_model_sha256": None,
        "threshold": float(artifact["threshold"]),
        "round_trip_cost": ROUND_TRIP_COST,
        "broker_orders_submitted": 0,
        "frozen_model_eligible": bool(artifact.get("paper_eligible", False)),
        "books": {
            "frozen_model": new_paper_book(capital),
            "online_challenger": new_paper_book(capital),
        },
        "benchmark": {
            "cash": float(capital),
            "quantity": 0,
            "entry_price": None,
            "entry_fee": 0.0,
            "equity_curve": [],
        },
        "decisions": [],
        "challenger_updates": [],
        "last_checked_at_ist": now.isoformat(),
        "notice": (
            "Shadow paper books intentionally evaluate candidate signals even if the "
            "model is not approved for execution. No broker orders are ever submitted."
        ),
    }


def _summary_book(book: Dict[str, Any]) -> Dict[str, Any]:
    equity = _portfolio_value(book)
    trades = book["closed_trades"]
    pnl = np.asarray([float(trade["net_pnl"]) for trade in trades])
    peak = float(book["starting_capital"])
    max_drawdown = 0.0
    for point in book["equity_curve"]:
        value = float(point["equity"])
        peak = max(peak, value)
        max_drawdown = min(max_drawdown, value / peak - 1)
    return {
        "starting_capital_inr": float(book["starting_capital"]),
        "current_equity_inr": float(equity),
        "net_pnl_inr": float(equity - book["starting_capital"]),
        "return_pct": float((equity / book["starting_capital"] - 1) * 100),
        "closed_trades": len(trades),
        "win_rate": float((pnl > 0).mean()) if len(pnl) else None,
        "max_drawdown_pct": float(max_drawdown * 100),
        "halted_for_drawdown": bool(book["halted_for_drawdown"]),
        "open_positions": len(book["positions"]),
        "pending_entries": len(book["pending_entries"]),
    }


def _finalize_state(
    state: Dict[str, Any],
    date: pd.Timestamp,
    completed: Mapping[str, pd.DataFrame],
) -> None:
    for book in state["books"].values():
        _liquidate_book(book, date, completed)
    _liquidate_benchmark(
        state["benchmark"],
        date,
        completed[BENCHMARK],
    )
    state["status"] = "complete"
    state["summary"] = {
        name: _summary_book(book) for name, book in state["books"].items()
    }
    capital = float(state["starting_capital_inr"])
    benchmark_curve = state["benchmark"]["equity_curve"]
    benchmark_equity = (
        float(benchmark_curve[-1]["equity"]) if benchmark_curve else capital
    )
    state["summary"]["NIFTYBEES"] = {
        "starting_capital_inr": capital,
        "current_equity_inr": benchmark_equity,
        "net_pnl_inr": benchmark_equity - capital,
        "return_pct": (benchmark_equity / capital - 1) * 100,
        "quantity": int(state["benchmark"]["quantity"]),
    }


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _write_state(path: Path, state: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(state, indent=2, allow_nan=False),
        encoding="utf-8",
    )
    os.replace(temporary, path)


def run_once(
    capital: float = 100_000,
    run_days: int = 90,
    state_path: Path = STATE_PATH,
    history_provider=download_market_history,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    import joblib

    current = now or datetime.now(INDIA)
    current = current.astimezone(INDIA) if current.tzinfo else current.replace(tzinfo=INDIA)
    if capital <= 0 or not math.isfinite(capital):
        raise ValueError("capital must be positive and finite")
    if run_days < 1:
        raise ValueError("run_days must be positive")

    state = (
        json.loads(state_path.read_text(encoding="utf-8"))
        if state_path.exists()
        else None
    )
    frozen_model_path = state_path.with_name(
        f"{state_path.stem}_frozen_model.joblib"
    )
    if state is not None:
        if not frozen_model_path.exists():
            raise FileNotFoundError(
                f"Frozen baseline snapshot is missing: {frozen_model_path}"
            )
        if state.get("frozen_model_sha256") != _file_sha256(frozen_model_path):
            raise RuntimeError("Frozen baseline snapshot does not match persisted paper state")
        artifact = joblib.load(frozen_model_path)
    else:
        artifact = joblib.load(MODEL_PATH)
    symbol_splits = artifact.get("symbol_split", {})
    symbols = sorted(symbol for symbol, split in symbol_splits.items() if split == "test")
    if not symbols:
        raise ValueError("Trained artifact has no sector-held-out test symbols")
    feature_names = artifact["feature_names"]
    variant = artifact.get("research_variants", {}).get("pattern_plus_context", {})
    parameters = variant.get("selected_hyperparameters")
    if not parameters:
        raise ValueError("Trained artifact is missing challenger hyperparameters")

    histories = history_provider(symbols)
    if BENCHMARK not in histories:
        raise ValueError(f"Market history provider omitted {BENCHMARK}")
    completed = {
        symbol: completed_daily_bars(frame, current)
        for symbol, frame in histories.items()
    }
    latest_dates = {}
    for symbol in symbols:
        frame = completed[symbol]
        if frame.empty:
            raise ValueError(f"{symbol} has no complete daily history")
        latest_dates[symbol] = frame.index[-1]
    newest_date = max(latest_dates.values())
    stale_symbols = {
        symbol: date.date().isoformat()
        for symbol, date in latest_dates.items()
        if current.date() - date.date() > timedelta(days=7)
    }
    if stale_symbols:
        raise RuntimeError(
            f"Yahoo Finance history is stale for held-out symbols: {stale_symbols}"
        )

    if state is not None:
        if state["symbols"] != symbols:
            raise ValueError("Paper state symbol universe differs from the model artifact")
        if float(state["starting_capital_inr"]) != float(capital):
            raise ValueError("Paper capital differs from persisted run; use its original amount")
        if int(state["run_days"]) != int(run_days):
            raise ValueError("Run duration differs from persisted paper state")
    else:
        frozen_model_path.parent.mkdir(parents=True, exist_ok=True)
        joblib.dump(artifact, frozen_model_path)
        state = _new_state(symbols, newest_date, capital, run_days, current, artifact)
        state["frozen_model_sha256"] = _file_sha256(frozen_model_path)
        samples, feature_frames = _prepare_model_inputs(symbols, completed)
        _record_signals_for_date(
            state,
            newest_date,
            symbols,
            samples,
            feature_frames,
            artifact,
            feature_names,
            parameters,
        )
        state["last_checked_at_ist"] = current.isoformat()
        _write_state(state_path, state)
        return {
            "status": "initialized_with_next_session_intents",
            "latest_bar": newest_date.date().isoformat(),
            "state_path": str(state_path),
            "symbols": len(symbols),
            "candidate_intents": {
                name: len(book["pending_entries"])
                for name, book in state["books"].items()
            },
            "capital_inr": float(capital),
            "broker_orders_submitted": 0,
        }

    if state["status"] == "complete":
        return {"status": "complete", "summary": state["summary"], "state_path": str(state_path)}

    start_date = pd.Timestamp(state["last_processed_date"])
    end_date = pd.Timestamp(state["end_date"])
    all_dates = sorted({
        date
        for symbol, frame in completed.items()
        if symbol != BENCHMARK
        for date in frame.index
        if start_date < date <= end_date
    })
    if not all_dates:
        state["last_checked_at_ist"] = current.isoformat()
        state["status_message"] = "No new completed NSE daily bar; paper books unchanged."
        if current.date() >= end_date.date():
            final_dates = [
                date for symbol, frame in completed.items()
                if symbol != BENCHMARK
                for date in frame.index
                if pd.Timestamp(state["paper_start_after"]) < date <= end_date
            ]
            if not final_dates:
                raise RuntimeError("Cannot finalize paper test without a completed post-start bar")
            _finalize_state(state, max(final_dates), completed)
        _write_state(state_path, state)
        return {
            "status": (
                "complete" if state["status"] == "complete"
                else "no_new_completed_bar"
            ),
            "state_path": str(state_path),
            "last_processed_date": state["last_processed_date"],
        }

    all_samples, feature_frames = _prepare_model_inputs(symbols, completed)

    benchmark_frame = completed[BENCHMARK]
    for date in all_dates:
        day_bars = {
            symbol: frame for symbol, frame in completed.items()
            if symbol != BENCHMARK and date in frame.index
        }
        for book in state["books"].values():
            process_paper_session(book, date, day_bars)
        _update_benchmark(state["benchmark"], date, benchmark_frame)
        _record_signals_for_date(
            state,
            date,
            symbols,
            all_samples,
            feature_frames,
            artifact,
            feature_names,
            parameters,
        )
        state["last_processed_date"] = date.date().isoformat()

    state["last_checked_at_ist"] = current.isoformat()
    state["status_message"] = f"Processed {len(all_dates)} new completed session(s)."
    if current.date() >= end_date.date():
        final_date = min(max(all_dates), end_date)
        _finalize_state(state, final_date, completed)
    else:
        state["summary"] = {
            name: _summary_book(book) for name, book in state["books"].items()
        }
        benchmark_curve = state["benchmark"]["equity_curve"]
        benchmark_equity = (
            float(benchmark_curve[-1]["equity"]) if benchmark_curve else float(capital)
        )
        state["summary"]["NIFTYBEES"] = {
            "starting_capital_inr": float(capital),
            "current_equity_inr": benchmark_equity,
            "net_pnl_inr": benchmark_equity - float(capital),
            "return_pct": (benchmark_equity / float(capital) - 1) * 100,
            "quantity": int(state["benchmark"]["quantity"]),
        }
    state["broker_orders_submitted"] = 0
    _write_state(state_path, state)
    return {
        "status": state["status"],
        "new_sessions": len(all_dates),
        "summary": state["summary"],
        "state_path": str(state_path),
        "broker_orders_submitted": 0,
    }


def _next_end_of_day_poll(now: datetime) -> datetime:
    current = now.astimezone(INDIA) if now.tzinfo else now.replace(tzinfo=INDIA)
    today_poll = current.replace(
        hour=POLL_TIME.hour,
        minute=POLL_TIME.minute,
        second=0,
        microsecond=0,
    )
    if current.weekday() < 5 and current < today_poll:
        return today_poll
    next_day = current.date() + timedelta(days=1)
    while next_day.weekday() >= 5:
        next_day += timedelta(days=1)
    return datetime.combine(next_day, POLL_TIME, tzinfo=INDIA)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--capital", type=float, default=100_000)
    parser.add_argument("--days", type=int, default=90)
    parser.add_argument("--state", type=Path, default=STATE_PATH)
    parser.add_argument("--loop", action="store_true", help="Run once per weekday after 16:00 IST")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    while True:
        try:
            result = run_once(args.capital, args.days, args.state)
            logger.info("Forward paper update: %s", result)
            if result.get("status") == "complete" or not args.loop:
                break
        except KeyboardInterrupt:
            logger.info("Forward paper run stopped by user")
            break
        except Exception:
            logger.exception("Forward paper update failed; state is unchanged")
            if not args.loop:
                raise
        if args.loop:
            poll_at = _next_end_of_day_poll(datetime.now(INDIA))
            seconds = max(1, int((poll_at - datetime.now(INDIA)).total_seconds()))
            logger.info("Next daily poll at %s", poll_at.isoformat())
            time.sleep(seconds)


if __name__ == "__main__":
    main()
