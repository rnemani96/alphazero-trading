import unittest

import pandas as pd

from scripts.evaluate_candlestick_portfolio import simulate_portfolio


class CandlestickPortfolioReplayTests(unittest.TestCase):
    def test_next_open_trade_applies_round_trip_cost_and_cash_limits(self):
        dates = pd.date_range("2023-01-03", periods=4, freq="B")
        prices = {
            "TEST": pd.DataFrame(
                {
                    "open": [100.0, 101.0, 103.0, 109.0],
                    "high": [101.0, 103.0, 109.0, 111.0],
                    "low": [99.0, 100.0, 102.0, 108.0],
                    "close": [100.0, 102.0, 108.0, 110.0],
                    "volume": [1000] * 4,
                },
                index=dates,
            )
        }
        candidates = pd.DataFrame([{
            "symbol": "TEST",
            "signal_date": pd.Timestamp("2023-01-02"),
            "entry_date": pd.Timestamp("2023-01-03"),
            "exit_date": pd.Timestamp("2023-01-06"),
            "probability": 0.9,
        }])

        metrics, trades = simulate_portfolio(
            candidates,
            prices,
            starting_capital=1000,
            threshold=0.5,
            max_positions=1,
            max_position_fraction=0.10,
        )

        self.assertEqual(metrics["executed_trades"], 1)
        self.assertEqual(trades[0]["quantity"], 1)
        self.assertAlmostEqual(trades[0]["fees"], 0.315)
        self.assertAlmostEqual(metrics["ending_equity"], 1009.685)

    def test_position_limit_skips_lower_probability_candidate(self):
        dates = pd.date_range("2023-01-03", periods=4, freq="B")
        prices = {
            symbol: pd.DataFrame(
                {
                    "open": [100.0] * 4,
                    "high": [101.0] * 4,
                    "low": [99.0] * 4,
                    "close": [100.0] * 4,
                    "volume": [1000] * 4,
                },
                index=dates,
            )
            for symbol in ("A", "B")
        }
        candidates = pd.DataFrame([
            {
                "symbol": "A",
                "signal_date": pd.Timestamp("2023-01-02"),
                "entry_date": pd.Timestamp("2023-01-03"),
                "exit_date": pd.Timestamp("2023-01-06"),
                "probability": 0.9,
            },
            {
                "symbol": "B",
                "signal_date": pd.Timestamp("2023-01-02"),
                "entry_date": pd.Timestamp("2023-01-03"),
                "exit_date": pd.Timestamp("2023-01-06"),
                "probability": 0.8,
            },
        ])

        metrics, trades = simulate_portfolio(
            candidates,
            prices,
            starting_capital=10_000,
            threshold=0.5,
            max_positions=1,
            max_position_fraction=0.10,
        )

        self.assertEqual([trade["symbol"] for trade in trades], ["A"])
        self.assertEqual(metrics["skipped_candidates"]["position_limit"], 1)

    def test_drawdown_halt_blocks_subsequent_entries(self):
        dates = pd.date_range("2023-01-03", periods=5, freq="B")
        prices = {
            "A": pd.DataFrame(
                {
                    "open": [100.0, 100.0, 100.0, 100.0, 100.0],
                    "high": [101.0, 101.0, 101.0, 101.0, 101.0],
                    "low": [79.0, 79.0, 79.0, 79.0, 79.0],
                    "close": [80.0, 80.0, 80.0, 80.0, 80.0],
                    "volume": [1000] * 5,
                },
                index=dates,
            ),
            "B": pd.DataFrame(
                {
                    "open": [100.0] * 5,
                    "high": [101.0] * 5,
                    "low": [99.0] * 5,
                    "close": [100.0] * 5,
                    "volume": [1000] * 5,
                },
                index=dates,
            ),
        }
        candidates = pd.DataFrame([
            {
                "symbol": "A",
                "signal_date": pd.Timestamp("2023-01-02"),
                "entry_date": pd.Timestamp("2023-01-03"),
                "exit_date": pd.Timestamp("2023-01-06"),
                "probability": 0.9,
            },
            {
                "symbol": "B",
                "signal_date": pd.Timestamp("2023-01-03"),
                "entry_date": pd.Timestamp("2023-01-04"),
                "exit_date": pd.Timestamp("2023-01-09"),
                "probability": 0.8,
            },
        ])

        metrics, trades = simulate_portfolio(
            candidates,
            prices,
            starting_capital=10_000,
            threshold=0.5,
            max_positions=2,
            max_position_fraction=0.5,
            max_drawdown_fraction=0.1,
        )

        self.assertTrue(metrics["max_drawdown_halt_triggered"])
        self.assertEqual(metrics["skipped_candidates"]["halted"], 1)
        self.assertEqual([trade["symbol"] for trade in trades], ["A"])


if __name__ == "__main__":
    unittest.main()
