"""Causal OHLCV features and inference for the daily candlestick model."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Optional, Sequence

import numpy as np
import pandas as pd

PATTERN_FLAGS = (
    "is_doji",
    "is_hammer",
    "is_shooting_star",
    "is_bull_engulfing",
    "is_bear_engulfing",
    "is_morning_star",
    "is_evening_star",
)

CANDLE_FEATURES = PATTERN_FLAGS + (
    "body_pct",
    "range_pct",
    "upper_wick_pct",
    "lower_wick_pct",
    "close_location",
    "gap_pct",
    "pattern_count_5",
)

CONTEXT_FEATURES = (
    "return_1d",
    "return_5d",
    "return_20d",
    "ema20_gap",
    "ema50_gap",
    "rsi14",
    "atr14_pct",
    "volatility20",
    "relative_volume20",
)

ALL_FEATURES = CANDLE_FEATURES + CONTEXT_FEATURES


def _normalize_ohlcv(frame: pd.DataFrame) -> pd.DataFrame:
    data = frame.copy()
    data.columns = [str(column).lower() for column in data.columns]
    timestamp_col = next(
        (column for column in ("timestamp", "datetime", "date") if column in data.columns),
        None,
    )
    if timestamp_col:
        data.index = pd.to_datetime(data.pop(timestamp_col), errors="coerce")
    else:
        data.index = pd.to_datetime(data.index, errors="coerce")
    if getattr(data.index, "tz", None) is not None:
        data.index = data.index.tz_localize(None)

    required = ("open", "high", "low", "close", "volume")
    missing = set(required) - set(data.columns)
    if missing:
        raise ValueError(f"OHLCV frame is missing required columns: {sorted(missing)}")
    data = data.loc[~data.index.isna(), list(required)].sort_index()
    data = data[~data.index.duplicated(keep="last")]
    data = data.apply(pd.to_numeric, errors="coerce")
    data = data.dropna(subset=list(required))
    if data.empty:
        raise ValueError("No complete OHLCV bars available")
    return data


def build_pattern_features(ohlcv: pd.DataFrame) -> pd.DataFrame:
    """Build only causal candle-shape, pattern, trend, and volume features."""
    from src.data.indicators import IndicatorEngine

    data = _normalize_ohlcv(ohlcv)
    data["_signal_date"] = data.index
    data = IndicatorEngine(data).add_candlestick().build()
    data.index = pd.DatetimeIndex(pd.to_datetime(data.pop("_signal_date")))

    open_price = data["open"]
    high = data["high"]
    low = data["low"]
    close = data["close"]
    volume = data["volume"]
    prev_close = close.shift(1)
    candle_range = (high - low).replace(0, np.nan)

    features = pd.DataFrame(index=data.index)
    for column in PATTERN_FLAGS:
        features[column] = data[column].fillna(False).astype("int8")

    features["body_pct"] = (close - open_price) / prev_close
    features["range_pct"] = (high - low) / prev_close
    features["upper_wick_pct"] = (
        high - pd.concat([open_price, close], axis=1).max(axis=1)
    ) / prev_close
    features["lower_wick_pct"] = (
        pd.concat([open_price, close], axis=1).min(axis=1) - low
    ) / prev_close
    features["close_location"] = (close - low) / candle_range
    features["gap_pct"] = open_price / prev_close - 1
    features["pattern_count_5"] = (
        features[list(PATTERN_FLAGS)].sum(axis=1).rolling(5, min_periods=1).sum()
    )

    features["return_1d"] = close.pct_change(1)
    features["return_5d"] = close.pct_change(5)
    features["return_20d"] = close.pct_change(20)
    ema20 = close.ewm(span=20, adjust=False).mean()
    ema50 = close.ewm(span=50, adjust=False).mean()
    features["ema20_gap"] = close / ema20 - 1
    features["ema50_gap"] = close / ema50 - 1

    delta = close.diff()
    avg_gain = delta.clip(lower=0).rolling(14, min_periods=14).mean()
    avg_loss = (-delta.clip(upper=0)).rolling(14, min_periods=14).mean()
    relative_strength = avg_gain / avg_loss.replace(0, np.nan)
    features["rsi14"] = 100 - 100 / (1 + relative_strength)
    features.loc[avg_loss.eq(0) & avg_gain.gt(0), "rsi14"] = 100

    true_range = pd.concat(
        [
            high - low,
            (high - prev_close).abs(),
            (low - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    features["atr14_pct"] = true_range.rolling(14, min_periods=14).mean() / close
    features["volatility20"] = close.pct_change().rolling(20, min_periods=20).std()
    volume_mean = volume.rolling(20, min_periods=20).mean()
    features["relative_volume20"] = volume / volume_mean.replace(0, np.nan)

    features = features.replace([np.inf, -np.inf], np.nan)
    return features


def build_labeled_samples(
    ohlcv: pd.DataFrame,
    horizon: int = 5,
    round_trip_cost: float = 0.003,
) -> pd.DataFrame:
    """Label each candle by next-open to horizon-close return after costs."""
    if not isinstance(horizon, int) or horizon < 1:
        raise ValueError("horizon must be a positive integer number of sessions")
    if not np.isfinite(round_trip_cost) or not 0 <= round_trip_cost < 1:
        raise ValueError("round_trip_cost must be finite and in [0, 1)")
    data = _normalize_ohlcv(ohlcv)
    features = build_pattern_features(data)
    aligned = data.reindex(features.index)
    dates = pd.Series(features.index, index=features.index)

    samples = features.copy()
    samples["entry_date"] = dates.shift(-1)
    samples["exit_date"] = dates.shift(-horizon)
    samples["net_forward_return"] = (
        aligned["close"].shift(-horizon) / aligned["open"].shift(-1)
        - 1.0
        - round_trip_cost
    )
    samples = samples.dropna(subset=["entry_date", "exit_date", "net_forward_return"])
    samples["target"] = (samples["net_forward_return"] > 0).astype("int8")
    return samples


class CandlestickPatternPredictor:
    """Load a research artifact and score the latest completed daily candle."""

    def __init__(self, model_path: Optional[Path] = None):
        import joblib

        path = model_path or (
            Path(__file__).resolve().parents[2]
            / "models"
            / "candlestick_pattern_model.joblib"
        )
        self.artifact = joblib.load(path)
        self.model = self.artifact["model"]
        self.feature_names: Sequence[str] = self.artifact["feature_names"]
        self.threshold = float(self.artifact["threshold"])

    def predict(self, ohlcv: pd.DataFrame, symbol: str = "") -> Dict[str, Any]:
        features = build_pattern_features(ohlcv)
        row = features.loc[:, self.feature_names].replace([np.inf, -np.inf], np.nan)
        row = row.dropna()
        if row.empty:
            return {
                "symbol": symbol,
                "signal": 0,
                "action": "HOLD",
                "reason": "Insufficient complete daily history for model features",
            }

        latest = row.iloc[[-1]]
        probability = float(self.model.predict_proba(latest)[0, 1])
        candidate_buy = probability >= self.threshold
        paper_eligible = bool(self.artifact.get("paper_eligible", False))
        active_buy = candidate_buy and paper_eligible
        pattern_names = [
            name for name in PATTERN_FLAGS if int(latest.iloc[0][name]) == 1
        ]
        return {
            "symbol": symbol,
            "signal_date": latest.index[0].date().isoformat(),
            "signal": 1 if active_buy else 0,
            "action": "BUY" if active_buy else "HOLD",
            "candidate_action": "BUY" if candidate_buy else "HOLD",
            "confidence": probability,
            "threshold": self.threshold,
            "pattern_features": pattern_names,
            "paper_eligible": paper_eligible,
            "reason": (
                "Candlestick model candidate is research-only until a pristine holdout passes"
                if candidate_buy and not paper_eligible
                else (
                    "Candlestick model probability cleared validation threshold"
                    if active_buy
                    else "Candlestick model probability below validation threshold"
                )
            ),
        }
