import unittest

import numpy as np
import pandas as pd

from scripts.historical_titan_backtest import _strategy_metrics, simulate_long_trade
from src.titan import Signal, TitanStrategyEngine


class TitanTimeframeTests(unittest.TestCase):
    def setUp(self):
        self.frame = pd.DataFrame({
            "open": [100, 101, 102, 103, 104],
            "high": [101, 102, 103, 104, 105],
            "low": [99, 100, 101, 102, 103],
            "close": [100, 101, 102, 103, 104],
            "volume": [1000] * 5,
        }, index=pd.date_range("2020-01-01", periods=5))

        def make_rule(strategy_id, timeframe):
            return lambda _df, _ind: Signal(
                strategy_id, strategy_id, "Test", 1, 0.6, "test", timeframe, {}
            )

        self.engine = TitanStrategyEngine()
        self.engine.strategies = [
            ("5", "5-minute", "Test", "5m", make_rule("5", "5m")),
            ("15", "15-minute", "Test", "15m", make_rule("15", "15m")),
            ("15D", "Mixed", "Test", "15m+1D", make_rule("15D", "15m+1D")),
        ]

    def test_5m_filter_does_not_match_15m_labels(self):
        signals = self.engine.compute_all(self.frame, timeframe="5m")
        self.assertEqual([signal.strategy_id for signal in signals], ["5"])

    def test_daily_filter_matches_explicit_daily_token(self):
        signals = self.engine.compute_all(self.frame, timeframe="1D")
        self.assertEqual([signal.strategy_id for signal in signals], ["15D"])

    def test_seasonal_signal_uses_historical_bar_date(self):
        january = self.frame.copy()
        january.index = pd.date_range("2020-01-01", periods=5)
        june = self.frame.copy()
        june.index = pd.date_range("2020-06-01", periods=5)
        self.assertEqual(self.engine.s4_seasonal(january, {}).signal, 1)
        self.assertEqual(self.engine.s4_seasonal(june, {}).signal, 0)

    def test_seasonal_signal_is_neutral_without_a_historical_date(self):
        frame = self.frame.copy()
        frame.index = range(len(frame))

        signal = self.engine.s4_seasonal(frame, {})

        self.assertEqual(signal.signal, 0)
        self.assertIn("Historical date", signal.reason)

    def test_unimplemented_or_duplicate_rules_are_not_registered(self):
        registered_ids = {
            strategy_id
            for strategy_id, *_ in TitanStrategyEngine().strategies
        }

        self.assertTrue({"T6", "S1", "S2", "S3", "V3"}.isdisjoint(registered_ids))

    def test_rsi_momentum_drop_is_a_sell_signal(self):
        signal = TitanStrategyEngine().s5_rsi_momentum(
            self.frame,
            {"rsi": np.array([65.0, 60.0, 50.0])},
        )

        self.assertEqual(signal.signal, -1)
        self.assertEqual(signal.strategy_name, "RSI Momentum Burst")


class TradeSimulationTests(unittest.TestCase):
    def test_enters_next_open_and_applies_round_trip_cost(self):
        frame = pd.DataFrame({
            "open": [90, 100, 100],
            "high": [91, 101, 104],
            "low": [89, 99, 99],
            "close": [90, 100, 103],
        }, index=pd.date_range("2020-01-01", periods=3))
        trade = simulate_long_trade(frame, np.array([1.0, 1.0, 1.0]), 0, 3)
        self.assertEqual(trade["entry_price"], 100)
        self.assertEqual(trade["exit_price"], 103)
        self.assertAlmostEqual(trade["net_return"], 0.027)

    def test_stop_wins_if_stop_and_target_are_both_hit(self):
        frame = pd.DataFrame({
            "open": [100, 100, 100],
            "high": [101, 104, 101],
            "low": [99, 98, 99],
            "close": [100, 100, 100],
        }, index=pd.date_range("2020-01-01", periods=3))
        trade = simulate_long_trade(frame, np.array([1.0, 1.0, 1.0]), 0, 3)
        self.assertAlmostEqual(trade["exit_price"], 98.5)
        self.assertAlmostEqual(trade["net_return"], -0.018)

    def test_trade_near_split_end_is_closed_at_last_available_close(self):
        frame = pd.DataFrame({
            "open": [100, 100, 101],
            "high": [101, 102, 103],
            "low": [99, 99, 100],
            "close": [100, 101, 102],
        }, index=pd.date_range("2020-01-01", periods=3))

        trade = simulate_long_trade(frame, np.array([1.0, 1.0, 1.0]), 1, 3)

        self.assertEqual(trade["exit_date"], "2020-01-03")
        self.assertAlmostEqual(trade["exit_price"], 102)

    def test_cluster_interval_matches_pooled_strategy_edge(self):
        baseline = {
            "A:2024-01": [-0.1] * 900 + [0.8] * 100,
            "B:2024-01": [1.0, -1.0],
        }
        trades = [
            {"cluster": "A:2024-01", "net_return": -0.1}
            for _ in range(900)
        ] + [{"cluster": "B:2024-01", "net_return": 1.0}]

        metrics = _strategy_metrics(trades, baseline, seed=7, bootstrap_samples=2000)

        self.assertLess(metrics["edge_vs_random_entry"], 0)
        self.assertLess(metrics["cluster_bootstrap_95pct_edge_ci"][0], 0)


if __name__ == "__main__":
    unittest.main()
