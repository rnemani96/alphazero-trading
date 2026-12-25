"""
src/backtest/engine.py  —  AlphaZero Capital
════════════════════════════════════════════
Full Backtesting Engine — Phase 7

Features:
  - Run registered benchmark rules on historical NSE data
  - Rolling test-window metrics (no strategy training or optimization)
  - Full metrics: Sharpe, Sortino, Max DD, Win Rate, Profit Factor, CAGR
  - Strategy ranking leaderboard
  - Slippage + commission model
  - Export to logs/backtest_results.json

Usage (from main.py post-market task):
    from src.backtest.engine import BacktestEngine
    engine = BacktestEngine()
    results = engine.run(symbols=['TCS', 'RELIANCE'], walk_forward=True)

CLI:
    python -m src.backtest.engine
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Any, Tuple

import numpy as np
import pandas as pd

from ..utils.stats import (
    sharpe, sortino, max_drawdown_from_returns,
    cagr,
)

logger = logging.getLogger("Backtest")

_ROOT        = Path(__file__).resolve().parents[2]
_LOG_DIR     = _ROOT / "logs"
_LOG_DIR.mkdir(exist_ok=True)
_RESULT_FILE = str(_LOG_DIR / "backtest_results.json")


# ── Indicator helpers ────────────────────────────────────────────────────────
def _atr(df: pd.DataFrame, n: int = 14) -> pd.Series:
    h, l, c = df['high'], df['low'], df['close']
    tr = pd.concat([h - l, (h - c.shift()).abs(), (l - c.shift()).abs()], axis=1).max(axis=1)
    return tr.ewm(span=n, adjust=False).mean()

class _Strategy:
    def __init__(self, strategy_id: str, name: str, category: str, timeframe: str):
        self.strategy_id = strategy_id
        self.name = name
        self.category = category
        self.timeframe = timeframe

    def __str__(self):
        return self.name


# ══════════════════════════════════════════════════════════════════════════════
# BACKTESTING ENGINE
# ══════════════════════════════════════════════════════════════════════════════

class BacktestEngine:
    """
    Runs all registered strategies on historical data and
    produces a ranked performance report.
    """

    def __init__(
        self,
        initial_capital: float = 1_000_000.0,
        commission:      float = 0.0005,    # 0.05% per trade
        slippage_bps:    int   = 10,         # 10 bps one-way slippage
    ):
        self.initial_capital = initial_capital
        self.commission      = commission
        self.slippage_bps    = slippage_bps
        from ..titan import TitanStrategyEngine

        self.titan_engine = TitanStrategyEngine()
        self.STRATEGIES = [
            _Strategy(strategy_id, name, category, timeframe)
            for strategy_id, name, category, timeframe, _fn in self.titan_engine.strategies
        ]

    @staticmethod
    def _timeframe_for_interval(interval: str) -> Optional[str]:
        normalized = str(interval).strip().lower()
        return {
            "1d": "1D",
            "1day": "1D",
            "5m": "5m",
            "5min": "5m",
            "15m": "15m",
            "15min": "15m",
        }.get(normalized)

    def _strategies_for_interval(self, interval: str) -> List[_Strategy]:
        timeframe = self._timeframe_for_interval(interval)
        if timeframe is None:
            return []
        return [
            strategy for strategy in self.STRATEGIES
            if timeframe in strategy.timeframe.split("+")
        ]

    def _build_signal_history(
        self,
        data_map: Dict[str, pd.DataFrame],
        timeframe: str,
    ) -> Tuple[Dict[str, pd.DataFrame], Dict[str, Dict[str, pd.Series]]]:
        """Evaluate the same registered TITAN rules causally over each bar."""
        prepared_data: Dict[str, pd.DataFrame] = {}
        signal_history: Dict[str, Dict[str, pd.Series]] = {}
        eligible = self._strategies_for_interval(timeframe)

        for symbol, raw_frame in data_map.items():
            frame = self.titan_engine.prepare_frame(raw_frame)
            prepared_data[symbol] = frame
            histories = {
                strategy.strategy_id: pd.Series(0, index=frame.index, dtype=int)
                for strategy in eligible
            }
            signal_history[symbol] = histories
            if len(frame) < 5 or not histories:
                continue

            indicators = self.titan_engine._compute_base(frame, symbol=symbol)
            for index in range(4, len(frame)):
                prefix_indicators = {
                    key: (
                        values[:index + 1]
                        if hasattr(values, "__len__") and len(values) == len(frame)
                        else values
                    )
                    for key, values in indicators.items()
                }
                for strategy_id, signal in self.titan_engine._compute_entries(
                    frame.iloc[:index + 1],
                    prefix_indicators,
                    symbol,
                    "TRENDING",
                    self._timeframe_for_interval(timeframe),
                ):
                    if strategy_id in histories:
                        histories[strategy_id].iat[index] = signal.signal

        return prepared_data, signal_history

    def run_stress_test(self, symbols: List[str], data_map: Dict[str, Any]):
        """Requirement #2.2: Parallel nightly stress-test to re-rank weights."""
        logger.info(f"🌙 Starting stress-test on {len(symbols)} symbols...")
        
        # Convert List[CandleBar] or list of dicts to pd.DataFrame
        df_map = {}
        for sym, bars in data_map.items():
            if bars:
                try:
                    dicts = [b.to_dict() if hasattr(b, 'to_dict') else b for b in bars]
                    df = pd.DataFrame(dicts)
                    df.columns = [c.lower() for c in df.columns]
                    if 'close' in df.columns:
                        df_map[sym] = df
                except Exception as e:
                    logger.debug(f"Failed to convert data for {sym}: {e}")
        
        # Override data loading if we have pre-fetched data
        results = self.run(symbols=symbols, walk_forward=False, save=True, data_map_override=df_map)
        return results

    # ── Public API ────────────────────────────────────────────────────────────

    def run(
        self,
        symbols:        Optional[List[str]] = None,
        start:          Optional[str] = None,
        end:            Optional[str] = None,
        interval:       str = '1d',
        walk_forward:   bool = True,
        save:           bool = True,
        data_map_override: Optional[Dict[str, pd.DataFrame]] = None,
    ) -> Dict[str, Any]:
        """
        Run full backtest.

        Args:
            symbols      : NSE symbols to test (defaults to NIFTY 10)
            start        : YYYY-MM-DD start date
            end          : YYYY-MM-DD end date
            interval     : yfinance interval string
            walk_forward : if True, run walk-forward validation in addition
            save         : persist results to logs/

        Returns:
            Full results dict with per-strategy metrics and rankings.
        """
        symbols = symbols or [
            'RELIANCE', 'TCS', 'HDFCBANK', 'INFY', 'ICICIBANK',
            'SBIN', 'WIPRO', 'TATAMOTORS', 'SUNPHARMA', 'MARUTI',
        ]
        end_dt   = datetime.now()
        start_dt = end_dt - timedelta(days=365)
        start    = start or start_dt.strftime('%Y-%m-%d')
        end      = end   or end_dt.strftime('%Y-%m-%d')

        logger.info("Backtest: %d symbols | %s→%s | interval=%s | wf=%s",
                    len(symbols), start, end, interval, walk_forward)

        if data_map_override:
            data_map = data_map_override
        else:
            data_map = self._load_data(symbols, start, end, interval)

        if not data_map:
            logger.warning("Backtest: no data loaded — aborting")
            return {}

        strategies = self._strategies_for_interval(interval)
        timeframe = self._timeframe_for_interval(interval)
        if not strategies or timeframe is None:
            logger.warning("Backtest: no registered TITAN rules for interval %s", interval)
            return {}

        data_map, signal_history = self._build_signal_history(data_map, timeframe)
        results: Dict[str, Dict] = {}

        for strat in strategies:
            try:
                res = self._run_strategy(strat, data_map, signal_history)
                results[strat.name] = res
                logger.info("  %-30s WR=%.1f%% Sharpe=%.2f DD=%.1f%% PF=%.2f trades=%d",
                            strat.name, res['win_rate']*100, res['sharpe'],
                            res['max_drawdown']*100, res['profit_factor'], res['total_trades'])
            except Exception as exc:
                logger.warning("Backtest: %s error — %s", strat.name, exc)

        # Walk-forward layer
        wf_results: Dict[str, Dict] = {}
        if walk_forward:
            wf_results = self._walk_forward(symbols, interval, strategies=strategies)

        # Merge and rank
        ranked = sorted(
            [{'strategy': k, **v} for k, v in results.items()],
            key=lambda x: x.get('profit_factor', 0),
            reverse=True,
        )

        summary = {
            'run_at':      datetime.now().isoformat(),
            'start':       start,
            'end':         end,
            'symbols':     symbols,
            'interval':    interval,
            'strategies':  results,
            'ranked':      ranked,
            'best':        ranked[0]['strategy'] if ranked else None,
            'worst':       ranked[-1]['strategy'] if ranked else None,
            'walk_forward': wf_results,
            'gate_check':  self._gate_check(ranked[0] if ranked else {}),
        }

        if save:
            self._persist(summary)

        logger.info("Backtest complete — best: %s | worst: %s",
                    summary['best'], summary['worst'])
        return summary

    # ── Walk-forward ──────────────────────────────────────────────────────────

    def _walk_forward(
        self,
        symbols:       List[str],
        interval:      str,
        test_months:   int = 1,
        windows:       int = 12,
        strategies:    Optional[List[_Strategy]] = None,
    ) -> Dict[str, Any]:
        """
        Measure raw strategy returns over successive trailing test windows.
        This does not train or optimize strategies.
        Returns per-strategy OOS metrics.
        """
        strategies = strategies or self._strategies_for_interval(interval)
        timeframe = self._timeframe_for_interval(interval)
        if not strategies or timeframe is None:
            return {}
        wf_out: Dict[str, List[Dict]] = {s.name: [] for s in strategies}
        now = datetime.now()

        for w in range(windows):
            test_end   = (now - timedelta(days=30 * w)).replace(
                hour=0, minute=0, second=0, microsecond=0
            )
            test_start = test_end - timedelta(days=30 * test_months)
            warmup_days = 400 if timeframe == "1D" else 30
            data_start = test_start - timedelta(days=warmup_days)
            ts = data_start.strftime('%Y-%m-%d')
            te = test_end.strftime('%Y-%m-%d')

            oos_data = self._load_data(symbols, ts, te, interval)
            if not oos_data:
                continue
            oos_data, signal_history = self._build_signal_history(oos_data, timeframe)

            for strat in strategies:
                try:
                    r = self._run_strategy(
                        strat,
                        oos_data,
                        signal_history,
                        test_start=test_start,
                        test_end=test_end,
                    )
                    r['window'] = f"W{w+1}_{test_start.strftime('%Y-%m')}"
                    wf_out[strat.name].append(r)
                except Exception as exc:
                    logger.warning("Walk-forward %s failed: %s", strat.name, exc)

        # Aggregate per strategy
        agg: Dict[str, Dict] = {}
        for sname, runs in wf_out.items():
            if not runs:
                continue
            df = pd.DataFrame(runs)
            agg[sname] = {
                'oos_sharpe':    round(df['sharpe'].mean(), 3),
                'oos_win_rate':  round(df['win_rate'].mean(), 3),
                'oos_max_dd':    round(df['max_drawdown'].mean(), 3),
                'oos_pf':        round(df['profit_factor'].mean(), 3),
                'windows':       len(runs),
                'grade':         self._grade(df['win_rate'].mean(), df['sharpe'].mean()),
            }

        return agg

    # ── Strategy simulation ───────────────────────────────────────────────────

    def _run_strategy(
        self,
        strategy: _Strategy,
        data_map: Dict[str, pd.DataFrame],
        signal_history: Dict[str, Dict[str, pd.Series]],
        test_start: Optional[datetime] = None,
        test_end: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """Simulate strategy across all symbols and aggregate."""
        all_returns: List[float] = []
        equity_curve: List[float] = [self.initial_capital]
        total_trades = wins = losses = 0
        gross_profit = gross_loss = 0.0

        for sym, df in data_map.items():
            if len(df) < 50:
                continue
            try:
                sigs = signal_history.get(sym, {}).get(strategy.strategy_id)
                if sigs is None:
                    continue
                start_index = 0
                end_index = len(df)
                if test_start is not None:
                    start_index = int(df.index.searchsorted(pd.Timestamp(test_start), side="left"))
                if test_end is not None:
                    end_index = int(df.index.searchsorted(pd.Timestamp(test_end), side="left"))
                if start_index >= end_index:
                    continue
                rets = self._simulate_trades(df, sigs, start_index, end_index)
                all_returns.extend(rets)
                for r in rets:
                    total_trades += 1
                    if r > 0:
                        wins         += 1
                        gross_profit += r
                    else:
                        losses       += 1
                        gross_loss   += abs(r)
            except Exception as exc:
                logger.debug("Strategy %s / %s: %s", strategy.name, sym, exc)

        if total_trades == 0:
            return self._empty()

        capital = self.initial_capital
        for r in all_returns:
            capital *= (1 + r)
            equity_curve.append(capital)

        arr      = np.array(all_returns, dtype=float)
        years    = len(all_returns) / TRADING_DAYS_YEAR if all_returns else 1
        _cagr    = cagr(self.initial_capital, capital, max(years, 0.01))

        return {
            'win_rate':      round(wins / max(total_trades, 1), 4),
            'profit_factor': round(gross_profit / max(gross_loss, 1e-9), 3),
            'sharpe':        round(sharpe(arr), 3),
            'sortino':       round(sortino(arr), 3),
            'max_drawdown':  round(max_drawdown_from_returns(arr), 4),
            'cagr':          round(_cagr, 4),
            'total_trades':  total_trades,
            'wins':          wins,
            'losses':        losses,
            'gross_profit':  round(gross_profit, 4),
            'gross_loss':    round(gross_loss, 4),
            'total_return':  round(float(arr.sum()), 4),
            'category':      strategy.category,
        }

    def _simulate_trades(
        self,
        df: pd.DataFrame,
        signals: pd.Series,
        start_index: int = 0,
        end_index: Optional[int] = None,
    ) -> List[float]:
        """
        Long-only simulation with next-open entries/exits and OHLC stop/target fills.
        If a bar touches both stop and target, assume the stop filled first.
        """
        end_index = len(df) if end_index is None else min(end_index, len(df))
        start_index = max(start_index, 0)
        if start_index >= end_index:
            return []

        atr_vals   = _atr(df).fillna(0)
        returns    = []
        in_trade   = False
        entry_p    = stop = target = 0.0

        cost = self.commission + self.slippage_bps / 10_000

        for i in range(start_index, end_index):
            open_p = float(df['open'].iloc[i])
            high   = float(df['high'].iloc[i])
            low    = float(df['low'].iloc[i])
            close  = float(df['close'].iloc[i])
            closed_this_bar = False

            if in_trade:
                exit_p = None
                if open_p <= stop:
                    exit_p = open_p
                elif open_p >= target:
                    exit_p = target
                elif low <= stop:
                    exit_p = stop
                elif high >= target:
                    exit_p = target
                elif i > 0 and int(signals.iloc[i - 1]) == -1:
                    exit_p = open_p
                elif i == end_index - 1:
                    exit_p = close

                if exit_p is not None:
                    net_return = (exit_p * (1 - cost)) / (entry_p * (1 + cost)) - 1
                    returns.append(round(net_return, 6))
                    in_trade = False
                    closed_this_bar = True

            if not in_trade and not closed_this_bar and i > 0 and i < end_index - 1 and int(signals.iloc[i - 1]) == 1:
                atr = float(atr_vals.iloc[i - 1])
                if np.isfinite(open_p) and open_p > 0 and np.isfinite(atr) and atr > 0:
                    entry_p = open_p
                    stop = entry_p - 1.5 * atr
                    target = entry_p + 3.0 * atr
                    in_trade = True

                    # The entry bar's high/low occur after the next-open fill.
                    if low <= stop:
                        exit_p = stop
                    elif high >= target:
                        exit_p = target
                    else:
                        exit_p = None
                    if exit_p is not None:
                        net_return = (exit_p * (1 - cost)) / (entry_p * (1 + cost)) - 1
                        returns.append(round(net_return, 6))
                        in_trade = False

        return returns

    # ── Data loading ──────────────────────────────────────────────────────────

    def _load_data(
        self,
        symbols: List[str],
        start:   str,
        end:     str,
        interval: str,
    ) -> Dict[str, pd.DataFrame]:
        data_map: Dict[str, pd.DataFrame] = {}

        # Try DataFetcher first
        try:
            from src.data.fetch import DataFetcher
            fetcher = DataFetcher({})
            fetch_interval = {
                "1d": "1day", "5m": "5min", "15m": "15min",
            }.get(interval.lower(), interval)
            for sym in symbols:
                try:
                    df = fetcher.get_ohlcv(sym, interval=fetch_interval, bars=600)
                    if df:
                        frame = pd.DataFrame(df)
                        frame.columns = [c.lower() for c in frame.columns]
                        frame = self._filter_date_range(frame, start, end)
                        if 'close' in frame.columns and len(frame) >= 30:
                            data_map[sym] = frame
                except Exception as exc:
                    logger.debug("DataFetcher history failed for %s: %s", sym, exc)
        except ImportError:
            pass

        # yfinance fills missing symbols and supplies dates not present in the
        # DataFetcher rolling cache.
        missing_symbols = [sym for sym in symbols if sym not in data_map]
        if missing_symbols:
            try:
                import yfinance as yf
                for sym in missing_symbols:
                    try:
                        ticker = sym if sym.endswith(".NS") or sym.startswith("^") else f"{sym}.NS"
                        df = yf.download(ticker, start=start, end=end,
                                         interval=interval, auto_adjust=True,
                                         progress=False)
                        if isinstance(df.columns, pd.MultiIndex):
                            df.columns = df.columns.get_level_values(0)
                        df.columns = [c.lower() for c in df.columns]
                        df = self._filter_date_range(df, start, end)
                        if 'close' in df.columns and len(df) >= 30:
                            data_map[sym] = df.dropna(subset=['close'])
                    except Exception as exc:
                        logger.debug("yfinance history failed for %s: %s", sym, exc)
            except ImportError:
                pass

        logger.info("Backtest data: %d / %d symbols loaded", len(data_map), len(symbols))
        return data_map

    @staticmethod
    def _filter_date_range(
        frame: pd.DataFrame,
        start: str,
        end: str,
    ) -> pd.DataFrame:
        """Filter dated OHLCV rows to [start, end); reject undated responses."""
        if frame.empty:
            return frame

        date_column = next(
            (column for column in ("timestamp", "datetime", "date") if column in frame.columns),
            None,
        )
        if date_column is not None:
            dates = pd.to_datetime(frame.pop(date_column), errors="coerce", utc=True)
            frame = frame.copy()
            frame.index = dates.dt.tz_localize(None)
        elif isinstance(frame.index, pd.DatetimeIndex):
            frame = frame.copy()
            if frame.index.tz is not None:
                frame.index = frame.index.tz_localize(None)
        else:
            return frame.iloc[0:0]

        start_date = pd.Timestamp(start)
        end_date = pd.Timestamp(end)
        valid_dates = ~frame.index.isna()
        frame = frame.loc[valid_dates]
        return frame.loc[(frame.index >= start_date) & (frame.index < end_date)]

    # ── Diagnostic metric thresholds ──────────────────────────────────────────

    def _gate_check(self, best: Dict) -> Dict[str, Any]:
        """Report metric thresholds; these trade-level stats are not live approval."""
        wr   = best.get('win_rate', 0)
        pf   = best.get('profit_factor', 0)
        dd   = best.get('max_drawdown', 1)
        sh   = best.get('sharpe', 0)
        gates = {
            'win_rate_55pct':     wr >= 0.55,
            'profit_factor_15':   pf >= 1.5,
            'max_dd_under_10pct': dd <= 0.10,
            'sharpe_above_12':    sh >= 1.2,
        }
        gates['all_passed'] = all(gates.values())
        return gates

    @staticmethod
    def _grade(wr: float, sh: float) -> str:
        if wr >= 0.60 and sh >= 1.5: return 'A'
        if wr >= 0.55 and sh >= 1.0: return 'B'
        if wr >= 0.50 and sh >= 0.5: return 'C'
        return 'D'

    @staticmethod
    def _empty() -> Dict[str, Any]:
        return {k: 0 for k in ['win_rate', 'profit_factor', 'sharpe', 'sortino',
                                 'max_drawdown', 'cagr', 'total_trades', 'wins',
                                 'losses', 'gross_profit', 'gross_loss', 'total_return']}

    def _persist(self, summary: Dict):
        try:
            tmp = _RESULT_FILE + '.tmp'
            with open(tmp, 'w') as f:
                json.dump(summary, f, indent=2, default=str)
            os.replace(tmp, _RESULT_FILE)
            logger.info("Backtest results → %s", _RESULT_FILE)
        except Exception as exc:
            logger.warning("Backtest persist failed: %s", exc)


TRADING_DAYS_YEAR = 252


# ── CLI ───────────────────────────────────────────────────────────────────────

if __name__ == '__main__':
    import sys
    logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(name)s] %(message)s')
    syms    = sys.argv[1:] or None
    engine  = BacktestEngine()
    results = engine.run(symbols=syms, walk_forward=True)

    print("\n" + "=" * 70)
    print("  ALPHAZERO CAPITAL — BACKTEST RESULTS")
    print("=" * 70)
    for rank, r in enumerate(results.get('ranked', []), 1):
        print(f"  #{rank:2d}  {r['strategy']:30}  "
              f"WR={r['win_rate']*100:.1f}%  "
              f"PF={r['profit_factor']:.2f}  "
              f"Sharpe={r['sharpe']:.2f}  "
              f"MaxDD={r['max_drawdown']*100:.1f}%  "
              f"Trades={r['total_trades']}")
    gates = results.get('gate_check', {})
    print("\n  Screening thresholds (not live approval):")
    for g, passed in gates.items():
        print(f"    {'✅' if passed else '❌'} {g}")
    print("=" * 70)
