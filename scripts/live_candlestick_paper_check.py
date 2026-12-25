"""Scan completed NSE daily candles and size paper-only candidate orders.

This script never connects to a broker or submits orders. It uses Yahoo Finance
daily data, which may be delayed, and does not treat an unfinished daily candle
as a pattern signal.
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import sys
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence
from zoneinfo import ZoneInfo

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.agents.candlestick_pattern_model import (  # noqa: E402
    CandlestickPatternPredictor,
    build_pattern_features,
)

DEFAULT_SYMBOLS = ("RELIANCE", "TCS", "HDFCBANK")
PAPER_REPORT_PATH = ROOT / "data" / "paper" / "candlestick_live_paper_check.json"
ROUND_TRIP_COST = 0.003
RISK_PER_TRADE = 0.005
MAX_POSITION_VALUE = 0.10
MAX_POSITIONS = 5
INDIA = ZoneInfo("Asia/Kolkata")

logger = logging.getLogger("CandlestickLivePaperCheck")


def fetch_daily_history(symbol: str) -> pd.DataFrame:
    """Fetch adjusted daily OHLCV from Yahoo Finance (not an execution quote)."""
    import yfinance as yf

    ticker = f"{symbol.upper()}.NS"
    downloaded = yf.download(
        ticker,
        period="2y",
        interval="1d",
        auto_adjust=True,
        progress=False,
        threads=False,
    )
    if downloaded is None or downloaded.empty:
        raise RuntimeError(f"No daily OHLCV returned for {ticker}")
    frame = downloaded.copy()
    if isinstance(frame.columns, pd.MultiIndex):
        matching_level = next(
            (
                level for level in range(frame.columns.nlevels)
                if ticker in frame.columns.get_level_values(level)
            ),
            None,
        )
        if matching_level is not None:
            frame = frame.xs(ticker, axis=1, level=matching_level, drop_level=True)
        if isinstance(frame.columns, pd.MultiIndex):
            frame.columns = frame.columns.get_level_values(-1)
    frame.columns = [str(column).lower() for column in frame.columns]
    required = ["open", "high", "low", "close", "volume"]
    missing = set(required) - set(frame.columns)
    if missing:
        raise ValueError(f"{ticker} history missing columns: {sorted(missing)}")
    frame = frame.loc[:, required]
    frame.index = pd.to_datetime(frame.index, errors="coerce")
    if frame.index.tz is not None:
        frame.index = frame.index.tz_convert(INDIA).tz_localize(None)
    frame = frame.loc[~frame.index.isna()].sort_index()
    frame = frame.loc[~frame.index.duplicated(keep="last")]
    frame = frame.apply(pd.to_numeric, errors="coerce").dropna()
    if frame.empty:
        raise ValueError(f"{ticker} has no complete daily bars")
    return frame


def completed_daily_bars(
    bars: pd.DataFrame,
    now: Optional[datetime] = None,
) -> pd.DataFrame:
    """Exclude today's partial bar until after the NSE cash session closes."""
    current = now or datetime.now(INDIA)
    current = current.astimezone(INDIA) if current.tzinfo else current.replace(tzinfo=INDIA)
    if current.weekday() < 5 and current.time() < time(15, 45):
        return bars.loc[bars.index.date < current.date()]
    return bars


def size_paper_candidate(
    capital: float,
    reference_price: float,
    atr14_pct: float,
    risk_fraction: float = RISK_PER_TRADE,
    max_position_fraction: float = MAX_POSITION_VALUE,
    round_trip_cost: float = ROUND_TRIP_COST,
) -> Dict[str, float]:
    """Size a hypothetical long order with both risk and cash caps."""
    values = (capital, reference_price, atr14_pct, risk_fraction, max_position_fraction, round_trip_cost)
    if not all(math.isfinite(value) for value in values):
        raise ValueError("Paper sizing inputs must be finite")
    if capital <= 0 or reference_price <= 0 or atr14_pct <= 0:
        raise ValueError("Capital, price, and ATR percentage must be positive")
    if not 0 <= risk_fraction <= 1 or not 0 < max_position_fraction <= 1:
        raise ValueError("Risk and position fractions are outside valid bounds")
    if not 0 <= round_trip_cost < 1:
        raise ValueError("round_trip_cost must be in [0, 1)")

    stop_distance = reference_price * atr14_pct * 1.5
    risk_budget = capital * risk_fraction
    max_value = capital * max_position_fraction
    estimated_entry_cost = round_trip_cost / 2
    quantity = min(
        math.floor(risk_budget / stop_distance),
        math.floor(max_value / (reference_price * (1 + estimated_entry_cost))),
        math.floor(capital / (reference_price * (1 + estimated_entry_cost))),
    )
    notional = quantity * reference_price
    return {
        "quantity": int(max(0, quantity)),
        "stop_distance": float(stop_distance),
        "risk_budget": float(risk_budget),
        "notional": float(notional),
        "estimated_entry_cost": float(notional * estimated_entry_cost),
        "cash_after_hypothetical_entry": float(capital - notional * (1 + estimated_entry_cost)),
    }


def run_paper_scan(
    symbols: Sequence[str],
    capital: float,
    predictor: CandlestickPatternPredictor,
    history_provider: Callable[[str], pd.DataFrame] = fetch_daily_history,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    if not math.isfinite(capital) or capital <= 0:
        raise ValueError("Paper capital must be a positive finite amount")
    if not symbols:
        raise ValueError("At least one symbol is required")

    scan_time = now or datetime.now(INDIA)
    if scan_time.tzinfo is None:
        scan_time = scan_time.replace(tzinfo=INDIA)
    else:
        scan_time = scan_time.astimezone(INDIA)

    results: List[Dict[str, Any]] = []
    intents: List[Dict[str, Any]] = []
    hypothetical_cash = float(capital)
    for symbol in symbols:
        bars = completed_daily_bars(history_provider(symbol), scan_time)
        if len(bars) < 60:
            raise ValueError(f"{symbol} has fewer than 60 completed daily bars")
        latest_date = bars.index[-1].date()
        if latest_date > scan_time.date() or scan_time.date() - latest_date > timedelta(days=7):
            raise ValueError(f"{symbol} daily feed is stale or dated in the future: {latest_date}")
        prediction = predictor.predict(bars, symbol=symbol)
        feature_rows = build_pattern_features(bars)
        latest_features = feature_rows.dropna().iloc[-1]
        latest_close = float(bars["close"].iloc[-1])

        result = {
            "symbol": symbol,
            "latest_completed_bar": bars.index[-1].date().isoformat(),
            "reference_close": latest_close,
            **prediction,
        }
        if prediction.get("action") == "BUY" and prediction.get("paper_eligible") is True:
            sizing = size_paper_candidate(
                hypothetical_cash,
                latest_close,
                float(latest_features["atr14_pct"]),
            )
            result["paper_sizing"] = sizing
            if sizing["quantity"] > 0 and len(intents) < MAX_POSITIONS:
                intents.append({
                    "symbol": symbol,
                    "side": "BUY",
                    **sizing,
                    "execution_status": "INTENT_ONLY_NOT_SUBMITTED",
                })
                hypothetical_cash = sizing["cash_after_hypothetical_entry"]
        else:
            result["paper_sizing"] = None
        results.append(result)

    return {
        "timestamp_ist": scan_time.isoformat(),
        "data_source": "Yahoo Finance adjusted daily OHLCV; may be delayed",
        "capital_inr": float(capital),
        "cash_remaining_inr": float(capital),
        "hypothetical_cash_after_intents_inr": hypothetical_cash,
        "positions": [],
        "broker_order_submitted": False,
        "order_intents": intents,
        "market_session_status": (
            "weekday_time_window; exchange holiday not verified"
            if scan_time.weekday() < 5 and time(9, 15) <= scan_time.time() < time(15, 30)
            else "outside_weekday_cash_session_or_exchange_holiday"
        ),
        "exchange_holiday_calendar_checked": False,
        "signals": results,
        "warning": (
            "Daily pattern signals are evaluated only on completed candles. "
            "Reference closes are not guaranteed next-session fills. "
            "No signal is tradable unless the model artifact passes its paper-eligibility gate."
        ),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--capital", type=float, default=100_000, help="Starting paper cash in INR")
    parser.add_argument("--symbols", nargs="+", default=list(DEFAULT_SYMBOLS))
    parser.add_argument("--model", type=Path, help="Research model artifact path")
    parser.add_argument("--output", type=Path, default=PAPER_REPORT_PATH)
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    predictor = CandlestickPatternPredictor(args.model)
    report = run_paper_scan(args.symbols, args.capital, predictor)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2), encoding="utf-8")
    logger.info(
        "Paper scan: %d symbols, %d actionable intents, cash ₹%s; no broker orders sent",
        len(report["signals"]),
        len(report["order_intents"]),
        f"{report['cash_remaining_inr']:,.0f}",
    )
    logger.info("Saved scan report to %s", args.output)


if __name__ == "__main__":
    main()
