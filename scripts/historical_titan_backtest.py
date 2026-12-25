"""Download long NSE daily history and evaluate TITAN's registered rules.

The default universe is selected from today's NIFTY 500 constituents by their
2019 average daily traded value. This is reproducible, but has survivorship
bias; supply a point-in-time symbol file to avoid that limitation.

Examples:
    python scripts/historical_titan_backtest.py
    python scripts/historical_titan_backtest.py --symbols-file symbols.txt
    python scripts/historical_titan_backtest.py --backtest-only
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import math
import re
import sys
import time
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
DATA_DIR = ROOT / "data" / "raw" / "historical_nse_daily_2010_2026"
LIQUIDITY_DIR = DATA_DIR / "liquidity_2019"
PRICES_DIR = DATA_DIR / "prices"
RESULTS_DIR = ROOT / "data" / "backtests"
MANIFEST_PATH = DATA_DIR / "manifest.json"

DEFAULT_START = "2010-01-01"
LIQUIDITY_START = "2019-01-01"
LIQUIDITY_END = "2020-01-01"
SPLITS = (
    ("train", "2010-01-01", "2019-01-01"),
    # 2019 is reserved for selecting the universe, not evaluating it.
    ("validation", "2020-01-01", "2023-01-01"),
    ("test", "2023-01-01", "2027-01-01"),
)
BENCHMARK = "NIFTYBEES"
MIN_LIQUIDITY_BARS = 180
MIN_RULE_HISTORY = 50
MAX_RULE_LOOKBACK = 252
TRADE_FIELDS = (
    "split", "strategy_id", "strategy", "symbol", "signal_date", "cluster",
    "entry_date", "exit_date", "entry_price", "exit_price", "gross_return", "net_return",
)
HOLDING_BARS = 20
ROUND_TRIP_COST = 0.003

logger = logging.getLogger("HistoricalTitanBacktest")


def _safe_name(symbol: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", symbol.upper())


def _yahoo_symbol(symbol: str) -> str:
    return symbol if symbol.endswith(".NS") or symbol.startswith("^") else f"{symbol}.NS"


def _extract_ticker(downloaded: pd.DataFrame, ticker: str) -> pd.DataFrame:
    if downloaded is None or downloaded.empty:
        return pd.DataFrame()
    if isinstance(downloaded.columns, pd.MultiIndex):
        for level in range(downloaded.columns.nlevels):
            if ticker in downloaded.columns.get_level_values(level):
                result = downloaded.xs(ticker, axis=1, level=level, drop_level=True)
                if isinstance(result.columns, pd.MultiIndex):
                    result.columns = result.columns.get_level_values(-1)
                return result
        return pd.DataFrame()
    return downloaded.copy()


def _normalize_prices(frame: pd.DataFrame) -> pd.DataFrame:
    if frame.empty:
        return pd.DataFrame(columns=["open", "high", "low", "close", "volume"])
    result = frame.copy()
    result.columns = [str(column).lower() for column in result.columns]
    required = ["open", "high", "low", "close", "volume"]
    if not set(required).issubset(result.columns):
        return pd.DataFrame(columns=required)
    result = result[required]
    result.index = pd.to_datetime(result.index, errors="coerce")
    if getattr(result.index, "tz", None) is not None:
        result.index = result.index.tz_localize(None)
    result = result.loc[~result.index.isna()].sort_index()
    result = result[~result.index.duplicated(keep="last")]
    result = result.apply(pd.to_numeric, errors="coerce")
    result = result.dropna(subset=["open", "high", "low", "close"])
    return result


def _download_batches(
    symbols: Sequence[str],
    start: str,
    end: str,
    batch_size: int = 20,
) -> Tuple[Dict[str, pd.DataFrame], List[str]]:
    try:
        import yfinance as yf
    except ImportError as exc:
        raise RuntimeError("Install the project's yfinance dependency to download data.") from exc

    downloaded: Dict[str, pd.DataFrame] = {}
    failed: List[str] = []
    yahoo_symbols = [_yahoo_symbol(symbol) for symbol in symbols]

    for batch_start in range(0, len(yahoo_symbols), batch_size):
        batch = yahoo_symbols[batch_start : batch_start + batch_size]
        response = pd.DataFrame()
        for attempt in range(3):
            try:
                response = yf.download(
                    " ".join(batch),
                    start=start,
                    end=end,
                    interval="1d",
                    auto_adjust=True,
                    group_by="ticker",
                    progress=False,
                    threads=4,
                )
                if not response.empty:
                    break
            except Exception as exc:
                logger.warning(
                    "Download batch %d/%d attempt %d failed: %s",
                    batch_start // batch_size + 1,
                    math.ceil(len(yahoo_symbols) / batch_size),
                    attempt + 1,
                    exc,
                )
            if attempt < 2:
                time.sleep(2 ** attempt)

        for ticker in batch:
            frame = _normalize_prices(_extract_ticker(response, ticker))
            if frame.empty:
                failed.append(ticker.removesuffix(".NS"))
            else:
                downloaded[ticker.removesuffix(".NS")] = frame
        time.sleep(0.25)

    return downloaded, failed


def _read_symbols_file(path: Path) -> List[str]:
    values = pd.read_csv(path, header=None).iloc[:, 0].astype(str).tolist()
    symbols = [value.strip().upper().removesuffix(".NS") for value in values]
    return list(dict.fromkeys(symbol for symbol in symbols if symbol and symbol != "NAN"))


def _load_candidate_symbols(symbols_file: Optional[Path]) -> Tuple[List[str], str]:
    if symbols_file:
        symbols = _read_symbols_file(symbols_file)
        if not symbols:
            raise ValueError(f"No symbols found in {symbols_file}")
        return symbols, f"User-provided file: {symbols_file}"
    from src.data.universe import get_nifty500_symbols

    symbols = get_nifty500_symbols()
    if len(symbols) < 50:
        raise RuntimeError(f"NSE returned only {len(symbols)} candidate symbols.")
    return symbols, "Current NSE NIFTY 500 constituents"


def _persist_prices(path: Path, frame: pd.DataFrame) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    frame.to_csv(path, index_label="date", float_format="%.8f")


def _read_prices(path: Path) -> pd.DataFrame:
    frame = pd.read_csv(path, index_col="date", parse_dates=["date"])
    return _normalize_prices(frame)


def _liquidity_rank(
    symbols: Sequence[str],
    symbols_file: Optional[Path],
    top: int,
    refresh: bool,
) -> Tuple[List[str], pd.DataFrame, List[str], str]:
    candidates, universe_source = _load_candidate_symbols(symbols_file)
    if symbols_file and len(candidates) <= top:
        return candidates, pd.DataFrame(), [], universe_source

    LIQUIDITY_DIR.mkdir(parents=True, exist_ok=True)
    missing = [
        symbol
        for symbol in candidates
        if refresh or not (LIQUIDITY_DIR / f"{_safe_name(symbol)}.csv").exists()
    ]
    failed: List[str] = []
    if missing:
        logger.info("Downloading 2019 liquidity history for %d candidate symbols", len(missing))
        frames, failed = _download_batches(missing, LIQUIDITY_START, LIQUIDITY_END)
        for symbol, frame in frames.items():
            _persist_prices(LIQUIDITY_DIR / f"{_safe_name(symbol)}.csv", frame)

    ranking: List[Dict[str, Any]] = []
    for symbol in candidates:
        path = LIQUIDITY_DIR / f"{_safe_name(symbol)}.csv"
        if not path.exists():
            continue
        frame = _read_prices(path)
        bars = frame.loc[(frame.index >= LIQUIDITY_START) & (frame.index < LIQUIDITY_END)]
        if len(bars) < MIN_LIQUIDITY_BARS:
            continue
        turnover = bars["close"] * bars["volume"]
        ranking.append({
            "symbol": symbol,
            "mean_daily_traded_value": float(turnover.mean()),
            "median_daily_traded_value": float(turnover.median()),
            "observations": int(len(bars)),
        })

    ranked = pd.DataFrame(ranking).sort_values(
        "mean_daily_traded_value", ascending=False, kind="stable"
    )
    ranked.to_csv(DATA_DIR / "universe_2019_liquidity.csv", index=False)
    if len(ranked) < top:
        raise RuntimeError(
            f"Only {len(ranked)} symbols had enough 2019 data to rank; need {top}. "
            f"Failed symbols: {failed[:20]}"
        )
    selected = ranked.head(top)["symbol"].tolist()
    return selected, ranked, failed, universe_source


def download_dataset(
    symbols_file: Optional[Path],
    top: int,
    start: str,
    end: str,
    refresh: bool = False,
) -> Dict[str, Any]:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    PRICES_DIR.mkdir(parents=True, exist_ok=True)
    selected, ranking, failed_liquidity, universe_source = _liquidity_rank(
        [], symbols_file, top, refresh
    )
    requested = list(dict.fromkeys(selected + [BENCHMARK]))
    missing = [
        symbol
        for symbol in requested
        if refresh or not (PRICES_DIR / f"{_safe_name(symbol)}.csv").exists()
    ]
    failed_prices: List[str] = []
    if missing:
        logger.info("Downloading %d selected instruments from %s through %s", len(missing), start, end)
        frames, failed_prices = _download_batches(missing, start, end)
        for symbol, frame in frames.items():
            _persist_prices(PRICES_DIR / f"{_safe_name(symbol)}.csv", frame)

    available = [
        symbol for symbol in requested
        if (PRICES_DIR / f"{_safe_name(symbol)}.csv").exists()
    ]
    missing_required = [symbol for symbol in selected if symbol not in available]
    if missing_required:
        raise RuntimeError(
            f"Historical data missing for {len(missing_required)} selected symbols: "
            f"{missing_required[:20]}"
        )

    manifest = {
        "source": "Yahoo Finance via yfinance",
        "downloaded_at": datetime.now().isoformat(),
        "adjusted_prices": True,
        "requested_start": start,
        "requested_end_exclusive": end,
        "universe_source": universe_source,
        "universe_selection": (
            "Top by 2019 average daily close*volume, among current NIFTY 500 constituents"
            if ranking.empty is False
            else "Exact user-provided symbols"
        ),
        "survivorship_bias_warning": (
            "The default current NIFTY 500 universe omits delisted/removed companies. "
            "Use a point-in-time symbol file for survivorship-bias-free research."
        ),
        "symbols": selected,
        "benchmark": BENCHMARK if BENCHMARK in available else None,
        "failed_liquidity_downloads": failed_liquidity,
        "failed_price_downloads": failed_prices,
        "splits": [
            {"name": name, "start_inclusive": split_start, "end_exclusive": split_end}
            for name, split_start, split_end in SPLITS
        ],
    }
    MANIFEST_PATH.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    logger.info(
        "Saved %d symbols and benchmark; data files: %s",
        len(selected),
        PRICES_DIR,
    )
    return manifest


def _prepare_frame(frame: pd.DataFrame) -> pd.DataFrame:
    from src.data.indicators import IndicatorEngine

    data = frame.copy()
    data["_date"] = data.index
    data = IndicatorEngine(data).add_candlestick().build()
    data.index = pd.DatetimeIndex(pd.to_datetime(data.pop("_date")))
    return data


def simulate_long_trade(
    frame: pd.DataFrame,
    atr_values: np.ndarray,
    signal_index: int,
    segment_end: int,
    holding_bars: int = HOLDING_BARS,
    round_trip_cost: float = ROUND_TRIP_COST,
) -> Optional[Dict[str, Any]]:
    """Enter next session's open; use conservative OHLC stop/target handling."""
    entry_index = signal_index + 1
    if entry_index >= segment_end or signal_index >= len(atr_values):
        return None

    entry_price = float(frame["open"].iloc[entry_index])
    atr = float(atr_values[signal_index])
    if not np.isfinite(entry_price) or entry_price <= 0 or not np.isfinite(atr) or atr <= 0:
        return None

    stop = entry_price - 1.5 * atr
    target = entry_price + 3.0 * atr
    last_index = min(entry_index + holding_bars, segment_end)
    exit_price: Optional[float] = None
    exit_index = entry_index

    for bar_index in range(entry_index, last_index):
        open_price = float(frame["open"].iloc[bar_index])
        high = float(frame["high"].iloc[bar_index])
        low = float(frame["low"].iloc[bar_index])
        close = float(frame["close"].iloc[bar_index])

        if open_price <= stop:
            exit_price = open_price
        elif open_price >= target:
            exit_price = target
        elif low <= stop:
            # If both levels are crossed in one daily bar, assume the adverse fill.
            exit_price = stop
        elif high >= target:
            exit_price = target
        elif bar_index == last_index - 1:
            exit_price = close

        if exit_price is not None:
            exit_index = bar_index
            break

    if exit_price is None:
        return None

    return {
        "entry_date": frame.index[entry_index].date().isoformat(),
        "exit_date": frame.index[exit_index].date().isoformat(),
        "entry_price": entry_price,
        "exit_price": exit_price,
        "gross_return": exit_price / entry_price - 1.0,
        "net_return": exit_price / entry_price - 1.0 - round_trip_cost,
    }


def _strategy_metrics(
    trades: Sequence[Dict[str, Any]],
    baseline_by_cluster: Dict[str, List[float]],
    seed: int,
    bootstrap_samples: int = 1000,
) -> Dict[str, Any]:
    if not trades:
        return {
            "trades": 0,
            "win_rate": None,
            "mean_net_return": None,
            "median_net_return": None,
            "random_entry_mean_net_return": None,
            "edge_vs_random_entry": None,
            "cluster_bootstrap_95pct_edge_ci": None,
        }

    returns = np.asarray([float(trade["net_return"]) for trade in trades])
    clusters: Dict[str, List[float]] = defaultdict(list)
    for trade in trades:
        clusters[trade["cluster"]].append(float(trade["net_return"]))

    paired_clusters = [
        cluster for cluster in clusters if baseline_by_cluster.get(cluster)
    ]
    paired_returns = [
        value for cluster in paired_clusters for value in clusters[cluster]
    ]
    baseline_values = [
        value for cluster in paired_clusters for value in baseline_by_cluster[cluster]
    ]
    baseline_mean = float(np.mean(baseline_values)) if baseline_values else None
    edge = (
        float(np.mean(paired_returns) - baseline_mean)
        if baseline_mean is not None else None
    )

    ci = None
    if len(paired_clusters) >= 2:
        rng = np.random.default_rng(seed)
        trade_sums = np.asarray(
            [sum(clusters[cluster]) for cluster in paired_clusters], dtype=float
        )
        trade_counts = np.asarray(
            [len(clusters[cluster]) for cluster in paired_clusters], dtype=float
        )
        baseline_sums = np.asarray(
            [sum(baseline_by_cluster[cluster]) for cluster in paired_clusters],
            dtype=float,
        )
        baseline_counts = np.asarray(
            [len(baseline_by_cluster[cluster]) for cluster in paired_clusters],
            dtype=float,
        )
        draws = rng.integers(
            0, len(paired_clusters), size=(bootstrap_samples, len(paired_clusters))
        )
        trade_means = trade_sums[draws].sum(axis=1) / trade_counts[draws].sum(axis=1)
        baseline_means = (
            baseline_sums[draws].sum(axis=1) / baseline_counts[draws].sum(axis=1)
        )
        edges = trade_means - baseline_means
        ci = [float(np.quantile(edges, 0.025)), float(np.quantile(edges, 0.975))]

    return {
        "trades": int(len(returns)),
        "win_rate": float((returns > 0).mean()),
        "mean_net_return": float(returns.mean()),
        "median_net_return": float(np.median(returns)),
        "random_entry_mean_net_return": baseline_mean,
        "edge_vs_random_entry": edge,
        "cluster_bootstrap_95pct_edge_ci": ci,
        "bootstrap_clusters": int(len(paired_clusters)),
    }


def _write_trade_rows(path: Path, trades: Sequence[Dict[str, Any]], append: bool) -> None:
    with path.open("a" if append else "w", newline="", encoding="utf-8") as output:
        writer = csv.DictWriter(output, fieldnames=TRADE_FIELDS)
        if not append:
            writer.writeheader()
        writer.writerows(trades)


def run_backtests() -> Dict[str, Any]:
    if not MANIFEST_PATH.exists():
        raise FileNotFoundError(f"Dataset manifest missing: {MANIFEST_PATH}. Download data first.")
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    symbols = manifest["symbols"]

    from src.titan import TitanStrategyEngine

    engine = TitanStrategyEngine()
    # Historical comparisons use the registered default rules, not parameters
    # previously optimized on a potentially overlapping period.
    engine.optimized_params = {}
    daily_rules = [
        (sid, name, timeframe, fn)
        for sid, name, _category, timeframe, fn in engine.strategies
        if "1D" in timeframe.split("+")
    ]
    rule_names = {sid: name for sid, name, _timeframe, _fn in daily_rules}

    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    trades_path = RESULTS_DIR / "historical_titan_trades.csv"
    trades_tmp = trades_path.with_suffix(".csv.tmp")
    summaries: Dict[str, Any] = {}
    rng_seed = 20191231

    for split_index, (split_name, split_start, split_end) in enumerate(SPLITS):
        split_trades: List[Dict[str, Any]] = []
        baseline_by_cluster: Dict[str, List[float]] = defaultdict(list)
        baseline_daily: List[float] = []

        for symbol in symbols:
            path = PRICES_DIR / f"{_safe_name(symbol)}.csv"
            if not path.exists():
                logger.warning("Missing data file for %s", symbol)
                continue
            frame = _prepare_frame(_read_prices(path))
            if len(frame) < MIN_RULE_HISTORY + HOLDING_BARS:
                logger.warning("Skipping %s: only %d daily bars", symbol, len(frame))
                continue
            indicators = engine._compute_base(frame, symbol=symbol)
            atr_values = indicators.get("atr14")
            if atr_values is None:
                continue

            segment_start = int(frame.index.searchsorted(pd.Timestamp(split_start), side="left"))
            segment_end = int(frame.index.searchsorted(pd.Timestamp(split_end), side="left"))
            first_signal = max(segment_start, MIN_RULE_HISTORY - 1)
            last_signal_exclusive = segment_end - 1
            if last_signal_exclusive <= first_signal:
                continue

            for signal_index in range(first_signal, last_signal_exclusive):
                timestamp = frame.index[signal_index]
                cluster = f"{symbol}:{timestamp.strftime('%Y-%m')}"
                random_trade = simulate_long_trade(
                    frame, atr_values, signal_index, segment_end
                )
                if random_trade:
                    baseline_by_cluster[cluster].append(random_trade["net_return"])
                    baseline_daily.append(random_trade["net_return"])

                prefix_start = max(0, signal_index + 1 - MAX_RULE_LOOKBACK)
                prefix = frame.iloc[prefix_start : signal_index + 1]
                prefix_indicators = {
                    key: values[prefix_start : signal_index + 1]
                    for key, values in indicators.items()
                    if hasattr(values, "__len__") and len(values) == len(frame)
                }
                for sid, signal in engine._compute_entries(
                    prefix, prefix_indicators, symbol, "TRENDING", "1D"
                ):
                    if signal.signal != 1:
                        continue
                    trade = simulate_long_trade(
                        frame, atr_values, signal_index, segment_end
                    )
                    if not trade:
                        continue
                    record = {
                        "split": split_name,
                        "strategy_id": sid,
                        "strategy": rule_names[sid],
                        "symbol": symbol,
                        "signal_date": timestamp.date().isoformat(),
                        "cluster": cluster,
                        **trade,
                    }
                    split_trades.append(record)

        strategy_summaries: Dict[str, Any] = {}
        for sid, name, _timeframe, _fn in daily_rules:
            trades = [trade for trade in split_trades if trade["strategy_id"] == sid]
            strategy_summaries[sid] = {
                "name": name,
                **_strategy_metrics(trades, baseline_by_cluster, rng_seed + len(strategy_summaries)),
            }

        benchmark_return = None
        benchmark_path = PRICES_DIR / f"{_safe_name(BENCHMARK)}.csv"
        if benchmark_path.exists():
            benchmark = _read_prices(benchmark_path)
            period = benchmark.loc[
                (benchmark.index >= split_start) & (benchmark.index < split_end)
            ]
            if len(period) > 1:
                benchmark_return = float(
                    period["close"].iloc[-1] / period["open"].iloc[0] - 1.0 - ROUND_TRIP_COST
                )

        summaries[split_name] = {
            "start_inclusive": split_start,
            "end_exclusive": split_end,
            "random_entry_mean_net_return": (
                float(np.mean(baseline_daily)) if baseline_daily else None
            ),
            "niftybees_buy_and_hold_net_return": benchmark_return,
            "strategies": strategy_summaries,
        }
        logger.info(
            "%s: %d signal trades across %d daily-eligible strategies",
            split_name,
            len(split_trades),
            len(daily_rules),
        )
        _write_trade_rows(trades_tmp, split_trades, append=split_index > 0)
        split_trades.clear()

    trades_tmp.replace(trades_path)
    metrics_path = RESULTS_DIR / "historical_titan_metrics.json"
    result = {
        "created_at": datetime.now().isoformat(),
        "data_manifest": str(MANIFEST_PATH.relative_to(ROOT)),
        "cost_round_trip": ROUND_TRIP_COST,
        "entry": "next session open",
        "stop_target": "1.5 x signal-day ATR stop; 3.0 x signal-day ATR target",
        "max_holding_bars": HOLDING_BARS,
        "same_bar_stop_and_target": "stop first",
        "timeframes_tested": ["1D", "15m+1D"],
        "train_validation_test_splits": summaries,
        "interpretation_warnings": [
            "This is overlapping per-signal analysis, not a portfolio backtest.",
            "The default current NIFTY 500 universe is survivorship biased.",
            "The user previously supplied 2023-2026 results, so this test interval is not a virgin holdout.",
            "Taxes, market impact, liquidity/participation limits, and corporate delistings are not modeled.",
            "NIFTYBEES return includes 0.3% assumed round-trip costs but no taxes.",
        ],
        "trades_csv": str(trades_path.relative_to(ROOT)),
    }
    metrics_path.write_text(json.dumps(result, indent=2), encoding="utf-8")
    logger.info("Wrote metrics to %s", metrics_path)
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--symbols-file", type=Path, help="Optional text/CSV file of NSE symbols.")
    parser.add_argument("--top", type=int, default=50, help="2019 liquidity-ranked symbols (default: 50).")
    parser.add_argument("--start", default=DEFAULT_START, help=f"History start date (default: {DEFAULT_START}).")
    parser.add_argument(
        "--end",
        default=(date.today() + timedelta(days=1)).isoformat(),
        help="Exclusive history end date (default: tomorrow).",
    )
    parser.add_argument("--refresh", action="store_true", help="Redownload cached data.")
    parser.add_argument("--backtest-only", action="store_true", help="Use already downloaded data only.")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if not args.backtest_only:
        download_dataset(args.symbols_file, args.top, args.start, args.end, args.refresh)
    result = run_backtests()
    for split_name, split in result["train_validation_test_splits"].items():
        leaders = sorted(
            split["strategies"].items(),
            key=lambda item: item[1]["edge_vs_random_entry"]
            if item[1]["edge_vs_random_entry"] is not None else -float("inf"),
            reverse=True,
        )[:5]
        logger.info(
            "%s leading daily rules by edge: %s",
            split_name,
            [(sid, round(values["edge_vs_random_entry"] * 100, 3)
              if values["edge_vs_random_entry"] is not None else None)
             for sid, values in leaders],
        )


if __name__ == "__main__":
    main()
