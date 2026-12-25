import unittest

import numpy as np
import pandas as pd

from src.backtest.engine import BacktestEngine
from src.titan import TitanStrategyEngine


class BacktestExecutionTests(unittest.TestCase):
    def setUp(self):
        self.engine = BacktestEngine(commission=0, slippage_bps=0)

    def test_enters_and_exits_on_next_open(self):
        frame = pd.DataFrame({
            "open": [99, 110, 112, 114],
            "high": [100, 112, 113, 115],
            "low": [98, 109, 111, 113],
            "close": [99, 111, 112, 114],
        })
        signals = pd.Series([1, 0, -1, 0])

        returns = self.engine._simulate_trades(frame, signals)

        self.assertEqual(len(returns), 1)
        self.assertAlmostEqual(returns[0], 114 / 110 - 1, places=5)

    def test_stop_fills_first_when_stop_and_target_hit_same_bar(self):
        frame = pd.DataFrame({
            "open": [100, 100, 100],
            "high": [101, 110, 101],
            "low": [99, 90, 99],
            "close": [100, 100, 100],
        })
        signals = pd.Series([1, 0, 0])

        returns = self.engine._simulate_trades(frame, signals)

        self.assertEqual(len(returns), 1)
        self.assertLess(returns[0], 0)

    def test_round_trip_cost_is_charged_once_per_side(self):
        frame = pd.DataFrame({
            "open": [99, 110, 112, 114],
            "high": [100, 112, 113, 115],
            "low": [98, 109, 111, 113],
            "close": [99, 111, 112, 114],
        })
        signals = pd.Series([1, 0, -1, 0])
        self.engine.commission = 0.001
        self.engine.slippage_bps = 10

        returns = self.engine._simulate_trades(frame, signals)

        self.assertAlmostEqual(returns[0], (114 * 0.998) / (110 * 1.002) - 1, places=5)

    def test_oos_simulation_uses_warmup_but_excludes_pre_window_trades(self):
        frame = pd.DataFrame({
            "open": [100, 90, 100, 106, 106],
            "high": [101, 91, 101, 107, 107],
            "low": [99, 89, 99, 105, 105],
            "close": [100, 90, 100, 106, 106],
        })
        signals = pd.Series([1, 1, 1, 0, 0])

        returns = self.engine._simulate_trades(frame, signals, start_index=2, end_index=4)

        self.assertEqual(len(returns), 1)
        self.assertAlmostEqual(returns[0], 0.06, places=5)

    def test_stop_exit_does_not_reenter_at_the_same_bar_open(self):
        frame = pd.DataFrame({
            "open": [100, 100, 100, 100],
            "high": [101, 101, 110, 101],
            "low": [99, 99, 90, 99],
            "close": [100, 100, 100, 100],
        })
        signals = pd.Series([1, 1, 1, 0])

        returns = self.engine._simulate_trades(frame, signals)

        self.assertEqual(len(returns), 1)

    def test_strategy_catalog_and_timeframes_come_from_titan(self):
        titan = TitanStrategyEngine()
        titan_ids = {strategy[0] for strategy in titan.strategies}
        backtest_ids = {strategy.strategy_id for strategy in self.engine.STRATEGIES}

        self.assertEqual(backtest_ids, titan_ids)
        daily_ids = {
            strategy.strategy_id
            for strategy in self.engine._strategies_for_interval("1d")
        }
        five_minute_ids = {
            strategy.strategy_id
            for strategy in self.engine._strategies_for_interval("5m")
        }
        self.assertIn("T1", daily_ids)
        self.assertNotIn("T2", daily_ids)
        self.assertIn("B1", five_minute_ids)
        self.assertNotIn("T2", five_minute_ids)
        self.assertEqual(self.engine._strategies_for_interval("1m"), [])

    def test_history_signals_match_live_titan_rule_evaluation(self):
        size = 65
        close = 100 + np.linspace(0, 15, size) + np.sin(np.arange(size) / 3)
        frame = pd.DataFrame({
            "open": close - 0.2,
            "high": close + 0.8,
            "low": close - 0.8,
            "close": close,
            "volume": np.full(size, 1000),
        }, index=pd.date_range("2024-01-01", periods=size, freq="D"))

        prepared, history = self.engine._build_signal_history({"TEST": frame}, "1D")
        for index in range(4, size):
            live_signals = self.engine.titan_engine.compute_all(
                prepared["TEST"].iloc[:index + 1],
                symbol="TEST",
                timeframe="1D",
            )
            expected = next(
                (signal.signal for signal in live_signals if signal.strategy_id == "T1"),
                0,
            )
            self.assertEqual(history["TEST"]["T1"].iat[index], expected)

    def test_data_fetcher_rows_are_filtered_to_requested_dates(self):
        frame = pd.DataFrame({
            "timestamp": ["2024-01-01", "2024-01-02", "2024-01-03"],
            "open": [1, 2, 3],
        })

        result = self.engine._filter_date_range(frame, "2024-01-02", "2024-01-03")

        self.assertEqual(len(result), 1)
        self.assertEqual(result.index[0], pd.Timestamp("2024-01-02"))
        undated = self.engine._filter_date_range(
            pd.DataFrame({"open": [1, 2]}),
            "2024-01-01",
            "2024-01-03",
        )
        self.assertTrue(undated.empty)


if __name__ == "__main__":
    unittest.main()
