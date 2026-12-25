"""Minute-by-minute, online-learning paper test using fresh OpenAlgo candles."""

from __future__ import annotations

import argparse
import copy
import json
import logging
import math
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, time as day_time, timedelta
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.agents.candlestick_pattern_model import (  # noqa: E402
    ALL_FEATURES,
    build_pattern_features,
)

INDIA = ZoneInfo("Asia/Kolkata")
MODEL_PATH = ROOT / "models" / "candlestick_pattern_model.joblib"
STATE_PATH = ROOT / "data" / "paper" / "intraday_online_paper_state.joblib"
EVENTS_PATH = ROOT / "data" / "paper" / "intraday_online_events.jsonl"
REPORT_DIR = ROOT / "data" / "paper" / "intraday_reports"
BENCHMARK = "NIFTYBEES"
FEATURE_HORIZON = 5
ROUND_TRIP_COST = 0.003
ONE_WAY_COST = ROUND_TRIP_COST / 2
SIGNAL_THRESHOLD = 0.60
WARMUP_SAMPLES = 500
MAX_FEED_LAG_SECONDS = 180
MAX_DECISION_LAG_SECONDS = 90
MAX_POSITIONS = 5
MAX_POSITION_FRACTION = 0.10
MAX_DRAWDOWN_FRACTION = 0.10
MARKET_OPEN = day_time(9, 15)
MARKET_CLOSE = day_time(15, 30)
POLL_SECONDS = 60
logger = logging.getLogger("IntradayOnlinePaper")


def _now_ist(now: Optional[datetime] = None) -> datetime:
    current = now or datetime.now(INDIA)
    return current.astimezone(INDIA) if current.tzinfo else current.replace(tzinfo=INDIA)


def _market_open(now: datetime) -> bool:
    return (
        now.weekday() < 5
        and MARKET_OPEN <= now.timetz().replace(tzinfo=None) < MARKET_CLOSE
    )


def _timestamp_ist(value: Any) -> pd.Timestamp:
    timestamp = pd.Timestamp(value)
    if timestamp.tzinfo is None:
        timestamp = timestamp.tz_localize(INDIA)
    else:
        timestamp = timestamp.tz_convert(INDIA)
    return timestamp.tz_localize(None)


def normalize_minute_bars(frame: pd.DataFrame, symbol: str) -> pd.DataFrame:
    data = frame.copy()
    data.columns = [str(column).lower() for column in data.columns]
    required = ("open", "high", "low", "close", "volume")
    missing = set(required) - set(data.columns)
    if missing:
        raise ValueError(f"{symbol} minute bars missing columns: {sorted(missing)}")
    data = data.loc[:, list(required)]
    data.index = pd.DatetimeIndex([_timestamp_ist(value) for value in data.index])
    data = data.sort_index()
    data = data.loc[~data.index.duplicated(keep="last")]
    data = data.apply(pd.to_numeric, errors="coerce")
    data = data.dropna(subset=list(required))
    data = data.loc[(data["open"] > 0) & (data["close"] > 0)]
    if data.empty:
        raise ValueError(f"{symbol} has no valid one-minute bars")
    return data


class OpenAlgoMinuteFeed:
    """Fetch one-minute candles from a configured OpenAlgo market-data bridge."""

    def __init__(self, api_key: Optional[str] = None, base_url: Optional[str] = None):
        self.api_key = api_key or os.getenv("OPENALGO_API_KEY") or os.getenv("OPENALGO_KEY")
        self.base_url = (
            base_url or os.getenv("OPENALGO_URL") or "http://127.0.0.1:5000"
        ).rstrip("/")
        if not self.api_key:
            raise RuntimeError(
                "Minute paper mode needs OPENALGO_API_KEY (or OPENALGO_KEY) and a "
                "running OpenAlgo data bridge. Yahoo's delayed feed is not used."
            )
        parsed_url = urlparse(self.base_url)
        if parsed_url.scheme != "https" and parsed_url.hostname not in {
            "localhost",
            "127.0.0.1",
            "::1",
        }:
            raise ValueError("OPENALGO_URL must use HTTPS unless it points to localhost")

    def _fetch_symbol(
        self,
        symbol: str,
        start_date: str,
        end_date: str,
    ) -> pd.DataFrame:
        import requests

        response = requests.post(
            f"{self.base_url}/api/v1/history",
            json={
                "apikey": self.api_key,
                "symbol": symbol,
                "exchange": "NSE",
                "interval": "1",
                "start_date": start_date,
                "end_date": end_date,
            },
            timeout=10,
        )
        response.raise_for_status()
        payload = response.json()
        if payload.get("status") != "success":
            raise RuntimeError(
                f"OpenAlgo minute history failed for {symbol}: "
                f"{payload.get('message', payload.get('error', 'unknown response'))}"
            )
        rows = payload.get("data", [])
        if isinstance(rows, dict):
            rows = rows.get("candles", [])
        if not isinstance(rows, list) or not rows:
            raise RuntimeError(f"OpenAlgo returned no one-minute bars for {symbol}")

        records = []
        index = []
        for row in rows:
            timestamp = row.get("datetime", row.get("timestamp", row.get("time")))
            if timestamp is None:
                raise ValueError(f"OpenAlgo bar for {symbol} has no timestamp")
            index.append(_timestamp_ist(timestamp))
            records.append({
                "open": float(row["open"]),
                "high": float(row["high"]),
                "low": float(row["low"]),
                "close": float(row["close"]),
                "volume": float(row.get("volume", 0)),
            })
        return normalize_minute_bars(
            pd.DataFrame(records, index=pd.DatetimeIndex(index)),
            symbol,
        )

    def fetch(
        self,
        symbols: Sequence[str],
        now: Optional[datetime] = None,
        lookback_days: int = 1,
    ) -> Dict[str, pd.DataFrame]:
        current = _now_ist(now)
        start_date = (current.date() - timedelta(days=lookback_days)).isoformat()
        end_date = current.date().isoformat()
        results: Dict[str, pd.DataFrame] = {}
        failures = []
        with ThreadPoolExecutor(max_workers=min(12, len(symbols))) as pool:
            futures = {
                pool.submit(self._fetch_symbol, symbol, start_date, end_date): symbol
                for symbol in symbols
            }
            for future in as_completed(futures):
                symbol = futures[future]
                try:
                    results[symbol] = future.result()
                except Exception as error:
                    failures.append(f"{symbol}: {error}")
        if failures:
            raise RuntimeError("OpenAlgo minute feed incomplete: " + "; ".join(failures))
        return results

    def fetch_quotes(
        self,
        symbols: Sequence[str],
        now: Optional[datetime] = None,
    ) -> Dict[str, Dict[str, Any]]:
        import requests

        current = _now_ist(now)

        def fetch_one(symbol: str) -> Dict[str, Any]:
            response = requests.post(
                f"{self.base_url}/api/v1/quotes",
                json={
                    "apikey": self.api_key,
                    "symbol": symbol,
                    "exchange": "NSE",
                },
                timeout=5,
            )
            response.raise_for_status()
            payload = response.json()
            if payload.get("status") != "success":
                raise RuntimeError(f"OpenAlgo quote failed for {symbol}")
            data = payload.get("data", {})
            price = data.get("ltp", data.get("close"))
            if price is None or not math.isfinite(float(price)) or float(price) <= 0:
                raise RuntimeError(f"OpenAlgo returned an invalid quote for {symbol}")
            return {
                "price": float(price),
                "received_at": current.isoformat(),
            }

        result = {}
        failures = []
        with ThreadPoolExecutor(max_workers=min(12, len(symbols))) as pool:
            futures = {pool.submit(fetch_one, symbol): symbol for symbol in symbols}
            for future in as_completed(futures):
                symbol = futures[future]
                try:
                    result[symbol] = future.result()
                except Exception as error:
                    failures.append(f"{symbol}: {error}")
        if failures:
            raise RuntimeError("OpenAlgo quote feed incomplete: " + "; ".join(failures))
        return result


def new_book(capital: float) -> Dict[str, Any]:
    return {
        "starting_capital": float(capital),
        "cash": float(capital),
        "positions": {},
        "pending_entries": [],
        "closed_trades": [],
        "peak_equity": float(capital),
        "equity": float(capital),
        "max_drawdown": 0.0,
        "halted_for_drawdown": False,
        "skipped": {
            "already_open": 0,
            "position_limit": 0,
            "drawdown_halt": 0,
            "quote_missing": 0,
        },
    }


def _portfolio_equity(book: Dict[str, Any], marks: Mapping[str, float]) -> float:
    market_value = sum(
        float(marks.get(symbol, position["entry_price"])) * int(position["quantity"])
        for symbol, position in book["positions"].items()
    )
    book["equity"] = float(book["cash"] + market_value)
    book["peak_equity"] = max(float(book["peak_equity"]), book["equity"])
    drawdown = book["equity"] / book["peak_equity"] - 1
    book["max_drawdown"] = min(float(book["max_drawdown"]), drawdown)
    if drawdown <= -MAX_DRAWDOWN_FRACTION:
        book["halted_for_drawdown"] = True
    return book["equity"]


def _close_position(
    book: Dict[str, Any],
    symbol: str,
    price: float,
    timestamp: pd.Timestamp,
) -> Dict[str, Any]:
    position = book["positions"].pop(symbol)
    quantity = int(position["quantity"])
    exit_fee = price * quantity * ONE_WAY_COST
    gross_pnl = (price - position["entry_price"]) * quantity
    net_pnl = gross_pnl - position["entry_fee"] - exit_fee
    book["cash"] += price * quantity - exit_fee
    trade = {
        **position,
        "exit_time": timestamp.isoformat(),
        "exit_price": float(price),
        "exit_fee": float(exit_fee),
        "gross_pnl": float(gross_pnl),
        "net_pnl": float(net_pnl),
    }
    book["closed_trades"].append(trade)
    return trade


def _fill_paper_candidate(
    book: Dict[str, Any],
    candidate: Dict[str, Any],
    price: float,
    timestamp: datetime,
) -> Optional[Dict[str, Any]]:
    symbol = candidate["symbol"]
    if book["halted_for_drawdown"]:
        book["skipped"]["drawdown_halt"] += 1
        return None
    if symbol in book["positions"]:
        book["skipped"]["already_open"] += 1
        return None
    if len(book["positions"]) >= MAX_POSITIONS:
        book["skipped"]["position_limit"] += 1
        return None
    if not math.isfinite(price) or price <= 0:
        book["skipped"]["quote_missing"] += 1
        return None
    max_notional = min(book["starting_capital"] * MAX_POSITION_FRACTION, book["cash"])
    quantity = min(
        math.floor(max_notional / price),
        math.floor(book["cash"] / (price * (1 + ONE_WAY_COST))),
    )
    if quantity <= 0:
        return None
    notional = quantity * price
    fee = notional * ONE_WAY_COST
    book["cash"] -= notional + fee
    book["positions"][symbol] = {
        "symbol": symbol,
        "signal_time": candidate["signal_time"],
        "entry_time": timestamp.isoformat(),
        "entry_price": float(price),
        "quantity": int(quantity),
        "entry_fee": float(fee),
        "probability": float(candidate["probability"]),
        "bars_held": 0,
    }
    return {
        "type": "paper_entry",
        "model": candidate["model"],
        "symbol": symbol,
        "signal_time": candidate["signal_time"],
        "timestamp": timestamp.isoformat(),
        "price": float(price),
        "quantity": int(quantity),
        "probability": float(candidate["probability"]),
        "execution": "OpenAlgo LTP snapshot plus modeled transaction costs; no broker order",
    }


def _process_book_bar(
    book: Dict[str, Any],
    symbol: str,
    bar_count: int,
    timestamp: pd.Timestamp,
    bar: Mapping[str, float],
    marks: Mapping[str, float],
) -> List[Dict[str, Any]]:
    events = []
    position = book["positions"].get(symbol)
    if position:
        position["bars_held"] += 1
        if position["bars_held"] >= FEATURE_HORIZON:
            trade = _close_position(book, symbol, float(bar["close"]), timestamp)
            events.append({
                "type": "paper_exit",
                "symbol": symbol,
                **trade,
            })
    _portfolio_equity(book, marks)
    return events


class IntradayPaperEngine:
    def __init__(
        self,
        symbols: Sequence[str],
        capital: float = 100_000,
        run_days: int = 90,
        state_path: Path = STATE_PATH,
        events_path: Path = EVENTS_PATH,
        report_dir: Path = REPORT_DIR,
    ):
        import joblib

        if not symbols:
            raise ValueError("At least one held-out symbol is required")
        if not math.isfinite(capital) or capital <= 0:
            raise ValueError("Starting paper capital must be positive and finite")
        if run_days < 1:
            raise ValueError("Paper duration must be a positive number of days")
        self.state_path = Path(state_path)
        self.events_path = Path(events_path)
        self.report_dir = Path(report_dir)
        self.is_new = not self.state_path.exists()
        if self.is_new:
            current = _now_ist()
            self.state: Dict[str, Any] = {
                "version": 1,
                "status": "active",
                "symbols": list(symbols),
                "starting_capital_inr": float(capital),
                "run_days": int(run_days),
                "created_at_ist": current.isoformat(),
                "end_date": (current.date() + timedelta(days=run_days)).isoformat(),
                "last_seen": {},
                "processed_live_bars": 0,
                "live_session_dates": [],
                "bar_counts": {symbol: 0 for symbol in symbols},
                "last_marks": {},
                "pending_labels": [],
                "warmup_features": [],
                "warmup_targets": [],
                "online_model": None,
                "frozen_model": None,
                "scaler": None,
                "model_ready": False,
                "trained_samples": 0,
                "books": {
                    "frozen": new_book(capital),
                    "online": new_book(capital),
                },
                "benchmark": {
                    "starting_capital": float(capital),
                    "cash": float(capital),
                    "quantity": 0,
                    "entry_time": None,
                    "equity": float(capital),
                },
                "metrics": {
                    name: {"n": 0, "correct": 0, "brier_sum": 0.0, "net_return_sum": 0.0}
                    for name in ("frozen", "online")
                },
                "session_metrics": {},
                "daily_reports": [],
                "last_report_date": None,
                "broker_orders_submitted": 0,
            }
        else:
            self.state = joblib.load(self.state_path)
            if self.state["symbols"] != list(symbols):
                raise ValueError("Persisted paper state uses a different symbol universe")
            if float(self.state["starting_capital_inr"]) != float(capital):
                raise ValueError("Persisted paper state uses different starting capital")
            if int(self.state["run_days"]) != int(run_days):
                raise ValueError("Persisted paper state uses a different run duration")
            stale_intents = []
            for name, book in self.state["books"].items():
                for candidate in book["pending_entries"]:
                    stale_intents.append({
                        "type": "paper_intent_cancelled",
                        "model": name,
                        "symbol": candidate["symbol"],
                        "signal_time": candidate["signal_time"],
                        "reason": "Runner restarted before quote-based paper fill",
                    })
                book["pending_entries"] = []
            self._write_events(stale_intents)
            self.save()

    def save(self) -> None:
        import joblib

        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.state_path.with_suffix(self.state_path.suffix + ".tmp")
        joblib.dump(self.state, temporary)
        os.replace(temporary, self.state_path)

    def _write_events(self, events: Sequence[Dict[str, Any]]) -> None:
        if not events:
            return
        self.events_path.parent.mkdir(parents=True, exist_ok=True)
        with self.events_path.open("a", encoding="utf-8") as output:
            for event in events:
                output.write(json.dumps(event, allow_nan=False, default=str) + "\n")

    def bootstrap(self, frames: Mapping[str, pd.DataFrame]) -> None:
        """Mark pre-start bars as seen; they are never treated as forward results."""
        expected = set(self.state["symbols"]) | {BENCHMARK}
        missing = expected - set(frames)
        if missing:
            raise ValueError(f"Initial minute history missing symbols: {sorted(missing)}")
        for symbol in expected:
            bars = normalize_minute_bars(frames[symbol], symbol)
            self.state["last_seen"][symbol] = bars.index[-1].isoformat()
            self.state["last_marks"][symbol] = float(bars["close"].iloc[-1])
        self.save()

    def _update_benchmark(
        self,
        timestamp: pd.Timestamp,
        bar: Mapping[str, float],
    ) -> Dict[str, Any]:
        benchmark = self.state["benchmark"]
        if benchmark["quantity"] == 0:
            price = float(bar["open"])
            quantity = math.floor(
                benchmark["cash"] / (price * (1 + ONE_WAY_COST))
            )
            if quantity > 0:
                notional = quantity * price
                fee = notional * ONE_WAY_COST
                benchmark["cash"] -= notional + fee
                benchmark["quantity"] = int(quantity)
                benchmark["entry_time"] = timestamp.isoformat()
                benchmark["entry_fee"] = fee
        benchmark["equity"] = float(
            benchmark["cash"] + benchmark["quantity"] * float(bar["close"])
        )
        return {
            "type": "benchmark_mark",
            "symbol": BENCHMARK,
            "timestamp": timestamp.isoformat(),
            "equity": benchmark["equity"],
        }

    def _mature_samples(
        self,
        symbol: str,
        bar_count: int,
        timestamp: pd.Timestamp,
        bar: Mapping[str, float],
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        remaining = []
        matured = []
        events = []
        session = self.state["session_metrics"].setdefault(
            timestamp.date().isoformat(),
            {
                "labels": 0,
                "trained_samples": 0,
                "prediction_metrics": {
                    name: {"n": 0, "correct": 0, "brier_sum": 0.0}
                    for name in ("frozen", "online")
                },
            },
        )
        for sample in self.state["pending_labels"]:
            if sample["symbol"] != symbol:
                remaining.append(sample)
                continue
            age = bar_count - int(sample["signal_bar"])
            if age == 1:
                sample["entry_open"] = float(bar["open"])
            if age < FEATURE_HORIZON:
                remaining.append(sample)
                continue
            if age > FEATURE_HORIZON or sample["entry_open"] is None:
                continue
            net_return = (
                float(bar["close"]) / float(sample["entry_open"])
                - 1.0
                - ROUND_TRIP_COST
            )
            target = int(net_return > 0)
            label = {
                "type": "outcome",
                "symbol": symbol,
                "signal_time": sample["signal_time"],
                "exit_time": timestamp.isoformat(),
                "net_return": float(net_return),
                "target": target,
                "frozen_probability": sample["frozen_probability"],
                "online_probability": sample["online_probability"],
            }
            for model_name in ("frozen", "online"):
                probability = sample[f"{model_name}_probability"]
                if probability is not None:
                    metrics = self.state["metrics"][model_name]
                    metrics["n"] += 1
                    metrics["correct"] += int((probability >= 0.5) == bool(target))
                    metrics["brier_sum"] += (float(probability) - target) ** 2
                    metrics["net_return_sum"] += net_return
                    daily_metrics = session["prediction_metrics"][model_name]
                    daily_metrics["n"] += 1
                    daily_metrics["correct"] += int((probability >= 0.5) == bool(target))
                    daily_metrics["brier_sum"] += (float(probability) - target) ** 2
            session["labels"] += 1
            matured.append({
                "features": sample["features"],
                "target": target,
            })
            events.append(label)
        self.state["pending_labels"] = remaining
        return matured, events

    def _learn(
        self,
        matured: Sequence[Dict[str, Any]],
        timestamp: pd.Timestamp,
    ) -> None:
        if not matured:
            return
        from sklearn.linear_model import SGDClassifier
        from sklearn.preprocessing import StandardScaler

        features = [item["features"] for item in matured]
        targets = [int(item["target"]) for item in matured]
        if not self.state["model_ready"]:
            self.state["warmup_features"].extend(features)
            self.state["warmup_targets"].extend(targets)
            if len(self.state["warmup_targets"]) < WARMUP_SAMPLES:
                return
            x = np.asarray(self.state["warmup_features"], dtype=float)
            y = np.asarray(self.state["warmup_targets"], dtype=np.int8)
            scaler = StandardScaler().fit(x)
            online = SGDClassifier(
                loss="log_loss",
                alpha=0.0005,
                random_state=20261225,
                learning_rate="optimal",
            )
            online.partial_fit(scaler.transform(x), y, classes=np.array([0, 1]))
            self.state["scaler"] = scaler
            self.state["online_model"] = online
            self.state["frozen_model"] = copy.deepcopy(online)
            self.state["model_ready"] = True
            self.state["trained_samples"] = int(len(y))
            self.state["warmup_features"] = []
            self.state["warmup_targets"] = []
        else:
            x = self.state["scaler"].transform(np.asarray(features, dtype=float))
            self.state["online_model"].partial_fit(
                x,
                np.asarray(targets, dtype=np.int8),
            )
            self.state["trained_samples"] += len(targets)
        session_date = timestamp.date().isoformat()
        session = self.state["session_metrics"].setdefault(
            session_date,
            {
                "labels": 0,
                "trained_samples": 0,
                "prediction_metrics": {
                    name: {"n": 0, "correct": 0, "brier_sum": 0.0}
                    for name in ("frozen", "online")
                },
            },
        )
        session["trained_samples"] += len(targets)

    def _predict(self, model_name: str, features: Sequence[float]) -> Optional[float]:
        model = self.state[f"{model_name}_model"]
        if model is None:
            return None
        row = self.state["scaler"].transform(np.asarray([features], dtype=float))
        return float(model.predict_proba(row)[0, 1])

    def _record_decision(
        self,
        symbol: str,
        timestamp: pd.Timestamp,
        bar_count: int,
        bar: Mapping[str, float],
        feature_row: Optional[pd.Series],
    ) -> List[Dict[str, Any]]:
        if timestamp.time() >= day_time(15, 25):
            return [{
                "type": "prediction_suppressed",
                "symbol": symbol,
                "timestamp": timestamp.isoformat(),
                "reason": "Five-minute label horizon would cross the NSE session close",
            }]
        if feature_row is None or feature_row.isna().any():
            return []
        features = [float(value) for value in feature_row.to_numpy(dtype=float)]
        if not all(math.isfinite(value) for value in features):
            return []
        probabilities = {
            name: self._predict(name, features) for name in ("frozen", "online")
        }
        events = [{
            "type": "prediction",
            "symbol": symbol,
            "timestamp": timestamp.isoformat(),
            "frozen_probability": probabilities["frozen"],
            "online_probability": probabilities["online"],
            "threshold": SIGNAL_THRESHOLD,
            "trained_samples": self.state["trained_samples"],
        }]
        sample = {
            "symbol": symbol,
            "signal_time": timestamp.isoformat(),
            "signal_bar": int(bar_count),
            "features": features,
            "entry_open": None,
            "frozen_probability": probabilities["frozen"],
            "online_probability": probabilities["online"],
        }
        self.state["pending_labels"].append(sample)
        for name in ("frozen", "online"):
            probability = probabilities[name]
            if probability is not None and probability >= SIGNAL_THRESHOLD:
                self.state["books"][name]["pending_entries"].append({
                    "symbol": symbol,
                    "model": name,
                    "signal_time": timestamp.isoformat(),
                    "signal_bar": int(bar_count),
                    "probability": probability,
                })
        return events

    def cancel_pending_entries(self, reason: str) -> int:
        events = []
        cancelled = 0
        for name, book in self.state["books"].items():
            for candidate in book["pending_entries"]:
                cancelled += 1
                events.append({
                    "type": "paper_intent_cancelled",
                    "model": name,
                    "symbol": candidate["symbol"],
                    "signal_time": candidate["signal_time"],
                    "reason": reason,
                })
            book["pending_entries"] = []
        self._write_events(events)
        if cancelled:
            self.save()
        return cancelled

    def execute_pending_entries(
        self,
        quotes: Mapping[str, Mapping[str, Any]],
        now: Optional[datetime] = None,
    ) -> Dict[str, int]:
        current = _now_ist(now)
        events = []
        filled = 0
        cancelled = 0
        for name, book in self.state["books"].items():
            candidates = sorted(
                book["pending_entries"],
                key=lambda item: (-float(item["probability"]), item["symbol"]),
            )
            book["pending_entries"] = []
            for candidate in candidates:
                quote = quotes.get(candidate["symbol"])
                if quote is None:
                    book["skipped"]["quote_missing"] += 1
                    cancelled += 1
                    events.append({
                        "type": "paper_intent_cancelled",
                        "model": name,
                        "symbol": candidate["symbol"],
                        "signal_time": candidate["signal_time"],
                        "reason": "No current OpenAlgo quote was available",
                    })
                    continue
                price = float(quote["price"])
                event = _fill_paper_candidate(book, candidate, price, current)
                if event is None:
                    continue
                self.state["last_marks"][candidate["symbol"]] = price
                events.append(event)
                filled += 1
            _portfolio_equity(book, self.state["last_marks"])
        self._write_events(events)
        self.save()
        return {"filled": filled, "cancelled": cancelled}

    def ingest(
        self,
        frames: Mapping[str, pd.DataFrame],
        now: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        current = _now_ist(now)
        symbols = list(self.state["symbols"])
        expected = set(symbols) | {BENCHMARK}
        if expected - set(frames):
            raise ValueError(f"Minute feed missing symbols: {sorted(expected - set(frames))}")
        normalized = {
            symbol: normalize_minute_bars(frames[symbol], symbol)
            for symbol in expected
        }
        cutoff = pd.Timestamp(current.replace(tzinfo=None)) - pd.Timedelta(seconds=60)
        completed = {
            symbol: frame.loc[frame.index <= cutoff]
            for symbol, frame in normalized.items()
        }
        if any(frame.empty for frame in completed.values()):
            return {"status": "waiting_for_completed_minute_bar", "processed_bars": 0}
        stale = {
            symbol: (current.replace(tzinfo=None) - frame.index[-1]).total_seconds()
            for symbol, frame in completed.items()
            if (current.replace(tzinfo=None) - frame.index[-1]).total_seconds()
            > MAX_FEED_LAG_SECONDS
        }
        if stale:
            return {"status": "stale_feed_blocked", "feed_lag_seconds": stale, "processed_bars": 0}

        feature_frames = {
            symbol: build_pattern_features(completed[symbol])
            for symbol in symbols
        }
        grouped: Dict[pd.Timestamp, Dict[str, pd.Series]] = {}
        for symbol, frame in completed.items():
            last_seen = self.state["last_seen"].get(symbol)
            last_seen_ts = pd.Timestamp(last_seen) if last_seen else None
            new = frame.loc[frame.index > last_seen_ts] if last_seen_ts is not None else frame.iloc[0:0]
            for timestamp, row in new.iterrows():
                if timestamp.date() != current.date():
                    continue
                grouped.setdefault(timestamp, {})[symbol] = row

        events: List[Dict[str, Any]] = []
        processed = 0
        latest_by_symbol = {
            symbol: max(
                timestamp for timestamp, bars in grouped.items()
                if symbol in bars
            )
            for symbol in symbols
            if any(symbol in bars for bars in grouped.values())
        }
        for timestamp in sorted(grouped):
            bars = grouped[timestamp]
            matured_batch = []
            current_features = {}
            for symbol, row in bars.items():
                bar = row.to_dict()
                self.state["last_seen"][symbol] = timestamp.isoformat()
                self.state["last_marks"][symbol] = float(bar["close"])
                if symbol == BENCHMARK:
                    events.append(self._update_benchmark(timestamp, bar))
                    processed += 1
                    continue
                count = int(self.state["bar_counts"].get(symbol, 0)) + 1
                self.state["bar_counts"][symbol] = count
                for name in ("frozen", "online"):
                    events.extend({
                        "model": name,
                        **event,
                    } for event in _process_book_bar(
                        self.state["books"][name],
                        symbol,
                        count,
                        timestamp,
                        bar,
                        self.state["last_marks"],
                    ))
                matured, outcome_events = self._mature_samples(
                    symbol,
                    count,
                    timestamp,
                    bar,
                )
                matured_batch.extend(matured)
                events.extend(outcome_events)
                features = feature_frames[symbol]
                feature_row = (
                    features.loc[timestamp, list(ALL_FEATURES)]
                    if timestamp in features.index else None
                )
                current_features[symbol] = (count, bar, feature_row)
                processed += 1

            self._learn(matured_batch, timestamp)
            if matured_batch:
                events.append({
                    "type": "model_update",
                    "timestamp": timestamp.isoformat(),
                    "new_labels": len(matured_batch),
                    "trained_samples": self.state["trained_samples"],
                    "model_ready": self.state["model_ready"],
                })
            for symbol, (count, bar, feature_row) in current_features.items():
                if latest_by_symbol.get(symbol) != timestamp:
                    continue
                lag_seconds = (
                    current.replace(tzinfo=None) - timestamp
                ).total_seconds()
                if lag_seconds > MAX_DECISION_LAG_SECONDS:
                    events.append({
                        "type": "prediction_suppressed",
                        "symbol": symbol,
                        "timestamp": timestamp.isoformat(),
                        "reason": "Latest completed minute arrived too late for next-bar simulation",
                        "feed_lag_seconds": lag_seconds,
                    })
                    continue
                events.extend(self._record_decision(
                    symbol,
                    timestamp,
                    count,
                    bar,
                    feature_row,
                ))

        if processed:
            self.state["processed_live_bars"] += processed
            live_dates = set(self.state["live_session_dates"])
            live_dates.update(timestamp.date().isoformat() for timestamp in grouped)
            self.state["live_session_dates"] = sorted(live_dates)
        self._write_events(events)
        self.save()
        return {
            "status": "updated" if processed else "no_new_minute_bars",
            "processed_bars": processed,
            "pending_paper_entries": sum(
                len(book["pending_entries"])
                for book in self.state["books"].values()
            ),
            "model_ready": bool(self.state["model_ready"]),
            "newly_matured_samples": sum(
                event["type"] == "outcome" for event in events
            ),
            "broker_orders_submitted": 0,
        }

    def finalize_session(self, now: Optional[datetime] = None) -> Optional[Dict[str, Any]]:
        current = _now_ist(now)
        if not self.state["live_session_dates"]:
            if current.date() >= pd.Timestamp(self.state["end_date"]).date():
                self.state["status"] = "incomplete_no_live_data"
                self.save()
            return None
        report_date = max(self.state["live_session_dates"])
        if self.state["last_report_date"] == report_date:
            if current.date() >= pd.Timestamp(self.state["end_date"]).date():
                self._liquidate_benchmark()
                self.state["status"] = "complete"
                if self.state["daily_reports"]:
                    final_report = self.state["daily_reports"][-1]
                    final_report["NIFTYBEES"]["final_exit_equity_inr"] = float(
                        self.state["benchmark"]["equity"]
                    )
                    final_report["NIFTYBEES"]["net_return_after_costs_pct"] = float(
                        (
                            self.state["benchmark"]["equity"]
                            / self.state["benchmark"]["starting_capital"]
                            - 1
                        ) * 100
                    )
                    path = self.report_dir / f"intraday_{final_report['date']}.json"
                    if path.exists():
                        path.write_text(
                            json.dumps(final_report, indent=2, allow_nan=False),
                            encoding="utf-8",
                        )
                self.save()
            return None
        events = []
        last_timestamp = max(pd.Timestamp(value) for value in self.state["last_seen"].values())
        for name, book in self.state["books"].items():
            for candidate in book["pending_entries"]:
                events.append({
                    "type": "paper_intent_cancelled",
                    "model": name,
                    "symbol": candidate["symbol"],
                    "signal_time": candidate["signal_time"],
                    "reason": "NSE session ended before quote-based paper fill",
                })
            book["pending_entries"] = []
            for symbol in list(book["positions"]):
                price = float(self.state["last_marks"][symbol])
                trade = _close_position(book, symbol, price, last_timestamp)
                events.append({"type": "session_close_exit", "model": name, **trade})
            _portfolio_equity(book, self.state["last_marks"])
        unresolved_count = len(self.state["pending_labels"])
        for sample in self.state["pending_labels"]:
            events.append({
                "type": "outcome_discarded",
                "symbol": sample["symbol"],
                "signal_time": sample["signal_time"],
                "reason": "Five-minute outcome did not mature before session close",
            })
        self.state["pending_labels"] = []
        benchmark = self.state["benchmark"]
        benchmark_price = float(self.state["last_marks"].get(BENCHMARK, 0))
        benchmark_mark = float(
            benchmark["cash"] + benchmark["quantity"] * benchmark_price
        )
        benchmark["equity"] = benchmark_mark
        is_final_session = current.date() >= pd.Timestamp(self.state["end_date"]).date()
        if is_final_session:
            self._liquidate_benchmark()
        session = self.state["session_metrics"].get(
            report_date,
            {
                "labels": 0,
                "trained_samples": 0,
                "prediction_metrics": {},
            },
        )
        summary = {
            "date": report_date,
            "live_bars_processed": int(self.state["processed_live_bars"]),
            "model_ready": bool(self.state["model_ready"]),
            "trained_samples": int(self.state["trained_samples"]),
            "session_labels": int(session["labels"]),
            "session_training_updates": int(session["trained_samples"]),
            "unresolved_labels_discarded": unresolved_count,
            "prediction_metrics": {
                name: {
                    "labeled_predictions": metrics["n"],
                    "accuracy": (
                        metrics["correct"] / metrics["n"] if metrics["n"] else None
                    ),
                    "brier_score": (
                        metrics["brier_sum"] / metrics["n"] if metrics["n"] else None
                    ),
                    "mean_net_forward_return_pct": (
                        metrics["net_return_sum"] / metrics["n"] * 100
                        if metrics["n"] else None
                    ),
                }
                for name, metrics in self.state["metrics"].items()
            },
            "today_prediction_metrics": {
                name: {
                    "labeled_predictions": metrics["n"],
                    "accuracy": (
                        metrics["correct"] / metrics["n"] if metrics["n"] else None
                    ),
                    "brier_score": (
                        metrics["brier_sum"] / metrics["n"] if metrics["n"] else None
                    ),
                }
                for name, metrics in session["prediction_metrics"].items()
            },
            "paper_books": {
                name: {
                    "equity_inr": float(book["equity"]),
                    "net_pnl_inr": float(book["equity"] - book["starting_capital"]),
                    "closed_trades": len(book["closed_trades"]),
                    "trades_today": sum(
                        pd.Timestamp(trade["exit_time"]).date().isoformat() == report_date
                        for trade in book["closed_trades"]
                    ),
                    "max_drawdown_pct": float(book["max_drawdown"] * 100),
                    "halted_for_drawdown": bool(book["halted_for_drawdown"]),
                }
                for name, book in self.state["books"].items()
            },
            "NIFTYBEES": {
                "equity_inr": benchmark_mark,
                "buy_and_hold_return_pct": float(
                    (benchmark_mark / benchmark["starting_capital"] - 1) * 100
                ),
            },
            "broker_orders_submitted": 0,
        }
        self.state["daily_reports"].append(summary)
        self.state["last_report_date"] = report_date
        if is_final_session:
            summary["NIFTYBEES"]["final_exit_equity_inr"] = float(
                benchmark["equity"]
            )
            summary["NIFTYBEES"]["net_return_after_costs_pct"] = float(
                (benchmark["equity"] / benchmark["starting_capital"] - 1) * 100
            )
        self._write_events(events)
        self.report_dir.mkdir(parents=True, exist_ok=True)
        (self.report_dir / f"intraday_{report_date}.json").write_text(
            json.dumps(summary, indent=2, allow_nan=False),
            encoding="utf-8",
        )
        if is_final_session:
            self.state["status"] = "complete"
        self.save()
        return summary

    def _liquidate_benchmark(self) -> None:
        benchmark = self.state["benchmark"]
        if benchmark["quantity"] <= 0:
            return
        price = float(self.state["last_marks"].get(BENCHMARK, 0))
        if price <= 0:
            return
        exit_fee = price * benchmark["quantity"] * ONE_WAY_COST
        benchmark["cash"] += price * benchmark["quantity"] - exit_fee
        benchmark["quantity"] = 0
        benchmark["equity"] = float(benchmark["cash"])


def _seconds_until_next_open(now: datetime) -> float:
    current = _now_ist(now)
    open_today = current.replace(
        hour=MARKET_OPEN.hour,
        minute=MARKET_OPEN.minute,
        second=0,
        microsecond=0,
    )
    if current.weekday() < 5 and current < open_today:
        next_open = open_today
    else:
        next_day = current.date() + timedelta(days=1)
        while next_day.weekday() >= 5:
            next_day += timedelta(days=1)
        next_open = datetime.combine(next_day, MARKET_OPEN, tzinfo=INDIA)
    return max(1.0, (next_open - current).total_seconds())


def _universe() -> List[str]:
    import joblib

    artifact = joblib.load(MODEL_PATH)
    splits = artifact.get("symbol_split", {})
    symbols = sorted(symbol for symbol, split in splits.items() if split == "test")
    if not symbols:
        raise ValueError("Trained artifact has no sector-held-out test symbols")
    return symbols


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--capital", type=float, default=100_000)
    parser.add_argument("--days", type=int, default=90)
    parser.add_argument("--state", type=Path, default=STATE_PATH)
    parser.add_argument("--events", type=Path, default=EVENTS_PATH)
    parser.add_argument("--reports", type=Path, default=REPORT_DIR)
    parser.add_argument("--loop", action="store_true", help="Poll every minute during NSE hours")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    symbols = _universe()
    engine = IntradayPaperEngine(
        symbols,
        args.capital,
        args.days,
        args.state,
        args.events,
        args.reports,
    )
    feed = OpenAlgoMinuteFeed()
    current = _now_ist()
    if engine.is_new:
        bootstrap_bars = feed.fetch(
            [*symbols, BENCHMARK],
            current,
            lookback_days=7,
        )
        engine.bootstrap(bootstrap_bars)
        logger.info(
            "Initialized live paper state from historical bars without scoring them. "
            "Start before the next NSE session for a full first session."
        )
        if not args.loop:
            return

    while True:
        current = _now_ist()
        if engine.state["status"] != "active":
            logger.info(
                "Minute paper run ended with status %s",
                engine.state["status"],
            )
            break
        if current.date() >= pd.Timestamp(engine.state["end_date"]).date() and (
            current.weekday() >= 5 or current.time() >= MARKET_CLOSE
        ):
            engine.finalize_session(current)
            if engine.state["status"] != "active":
                break
        if not _market_open(current):
            if current.weekday() < 5 and current.time() >= MARKET_CLOSE:
                report = engine.finalize_session(current)
                if report:
                    logger.info("Daily paper evaluation: %s", report)
            if not args.loop:
                break
            time.sleep(_seconds_until_next_open(current))
            continue
        started = time.monotonic()
        try:
            frames = feed.fetch([*symbols, BENCHMARK], current, lookback_days=1)
            result = engine.ingest(frames, current)
            pending_symbols = sorted({
                candidate["symbol"]
                for book in engine.state["books"].values()
                for candidate in book["pending_entries"]
            })
            if pending_symbols:
                try:
                    quotes = feed.fetch_quotes(pending_symbols)
                except Exception:
                    engine.cancel_pending_entries(
                        "OpenAlgo quote request failed; candidate was not carried forward"
                    )
                    raise
                result["paper_execution"] = engine.execute_pending_entries(quotes)
            logger.info("Minute paper tick: %s", result)
        except Exception:
            logger.exception("Minute paper tick failed; no order was sent")
            if not args.loop:
                raise
        if not args.loop:
            break
        time.sleep(max(1, POLL_SECONDS - (time.monotonic() - started)))


if __name__ == "__main__":
    main()
