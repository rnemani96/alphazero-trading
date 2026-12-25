import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import joblib
import numpy as np
import pandas as pd

import scripts.run_candlestick_forward_paper as forward_paper
from src.agents.candlestick_pattern_model import ALL_FEATURES


INDIA = ZoneInfo("Asia/Kolkata")


class ConstantBuyModel:
    def predict_proba(self, features):
        return np.tile([0.2, 0.8], (len(features), 1))


class ConstantHoldModel:
    def predict_proba(self, features):
        return np.tile([0.8, 0.2], (len(features), 1))


def make_daily_bars(rows=610, end="2025-01-03", start_price=100.0):
    rng = np.random.default_rng(26)
    close = start_price * np.cumprod(1 + rng.normal(0.0003, 0.012, rows))
    open_price = close * (1 + rng.normal(0, 0.004, rows))
    return pd.DataFrame(
        {
            "open": open_price,
            "high": np.maximum(open_price, close) * 1.01,
            "low": np.minimum(open_price, close) * 0.99,
            "close": close,
            "volume": rng.integers(10_000, 100_000, rows),
        },
        index=pd.bdate_range(end=end, periods=rows),
    )


class CandlestickForwardPaperTests(unittest.TestCase):
    def test_only_fully_matured_outcomes_train_challenger(self):
        samples = pd.DataFrame({
            "signal_date": pd.to_datetime([
                "2025-01-01",
                "2025-01-02",
                "2025-01-03",
            ]),
            "exit_date": pd.to_datetime([
                "2025-01-06",
                "2025-01-07",
                "2025-01-08",
            ]),
            "target": [0, 1, 0],
        })
        for feature in ALL_FEATURES:
            samples[feature] = 0.0

        matured = forward_paper.matured_training_rows(
            samples,
            pd.Timestamp("2025-01-07"),
        )

        self.assertEqual(len(matured), 1)
        self.assertEqual(matured.iloc[0]["exit_date"], pd.Timestamp("2025-01-06"))

    def test_session_fills_next_open_and_exits_after_five_closes_with_costs(self):
        book = forward_paper.new_paper_book(10_000)
        dates = pd.bdate_range("2025-01-06", periods=5)
        prices = pd.DataFrame(
            {
                "open": [100.0] * 5,
                "high": [111.0] * 5,
                "low": [99.0] * 5,
                "close": [110.0] * 5,
                "volume": [1_000] * 5,
            },
            index=dates,
        )
        forward_paper.schedule_candidate(book, {
            "symbol": "TEST",
            "signal_date": "2025-01-03",
            "probability": 0.8,
            "threshold": 0.5,
        })

        for date in dates[:4]:
            forward_paper.process_paper_session(book, date, {"TEST": prices})
        self.assertIn("TEST", book["positions"])
        self.assertEqual(book["positions"]["TEST"]["bars_held"], 4)

        forward_paper.process_paper_session(book, dates[4], {"TEST": prices})

        self.assertNotIn("TEST", book["positions"])
        self.assertEqual(len(book["closed_trades"]), 1)
        self.assertAlmostEqual(book["closed_trades"][0]["net_pnl"], 96.85)
        self.assertAlmostEqual(book["cash"], 10_096.85)

    def test_daily_run_persists_frozen_baseline_and_is_idempotent(self):
        dates = pd.bdate_range(end="2025-01-03", periods=610)
        stock = make_daily_bars(rows=len(dates), end="2025-01-03")
        benchmark = make_daily_bars(rows=len(dates), end="2025-01-03", start_price=200)
        artifact = {
            "model": ConstantBuyModel(),
            "feature_names": list(ALL_FEATURES),
            "threshold": 0.5,
            "research_variants": {
                "pattern_plus_context": {
                    "selected_hyperparameters": {
                        "learning_rate": 0.05,
                        "max_leaf_nodes": 15,
                    }
                }
            },
            "symbol_split": {"TEST": "test"},
            "paper_eligible": False,
        }

        def history_provider(_symbols):
            return {"TEST": stock, "NIFTYBEES": benchmark}

        with tempfile.TemporaryDirectory() as directory:
            model_path = Path(directory) / "model.joblib"
            state_path = Path(directory) / "forward.json"
            joblib.dump(artifact, model_path)
            with patch.object(forward_paper, "MODEL_PATH", model_path):
                initialized = forward_paper.run_once(
                    state_path=state_path,
                    history_provider=history_provider,
                    now=datetime(2025, 1, 3, 17, tzinfo=INDIA),
                )
                self.assertEqual(
                    initialized["status"],
                    "initialized_with_next_session_intents",
                )
                self.assertEqual(
                    initialized["candidate_intents"]["frozen_model"],
                    1,
                )
                self.assertTrue(state_path.with_name("forward_frozen_model.joblib").exists())
                artifact["model"] = ConstantHoldModel()
                joblib.dump(artifact, model_path)

                next_date = pd.Timestamp("2025-01-06")
                extra_bar = stock.iloc[[-1]].copy()
                extra_bar.index = [next_date]
                stock = pd.concat([stock, extra_bar])
                extra_benchmark_bar = benchmark.iloc[[-1]].copy()
                extra_benchmark_bar.index = [next_date]
                benchmark = pd.concat([benchmark, extra_benchmark_bar])

                first_update = forward_paper.run_once(
                    state_path=state_path,
                    history_provider=history_provider,
                    now=datetime(2025, 1, 6, 17, tzinfo=INDIA),
                )
                self.assertEqual(first_update["new_sessions"], 1)

                next_date = pd.Timestamp("2025-01-07")
                extra_bar = stock.iloc[[-1]].copy()
                extra_bar.index = [next_date]
                stock = pd.concat([stock, extra_bar])
                extra_benchmark_bar = benchmark.iloc[[-1]].copy()
                extra_benchmark_bar.index = [next_date]
                benchmark = pd.concat([benchmark, extra_benchmark_bar])
                second_update = forward_paper.run_once(
                    state_path=state_path,
                    history_provider=history_provider,
                    now=datetime(2025, 1, 7, 17, tzinfo=INDIA),
                )
                self.assertEqual(second_update["new_sessions"], 1)

                saved = json.loads(state_path.read_text(encoding="utf-8"))
                self.assertEqual(saved["broker_orders_submitted"], 0)
                self.assertIn("TEST", saved["books"]["frozen_model"]["positions"])
                self.assertTrue(saved["challenger_updates"][-1]["trained"])
                decision_count = len(saved["decisions"])

                repeated = forward_paper.run_once(
                    state_path=state_path,
                    history_provider=history_provider,
                    now=datetime(2025, 1, 7, 17, tzinfo=INDIA),
                )
                self.assertEqual(repeated["status"], "no_new_completed_bar")
                saved_again = json.loads(state_path.read_text(encoding="utf-8"))
                self.assertEqual(len(saved_again["decisions"]), decision_count)

    def test_loop_scheduling_skips_weekends(self):
        saturday = datetime(2026, 12, 26, 12, tzinfo=INDIA)

        next_poll = forward_paper._next_end_of_day_poll(saturday)

        self.assertEqual(next_poll.weekday(), 0)
        self.assertEqual(next_poll.date().isoformat(), "2026-12-28")


if __name__ == "__main__":
    unittest.main()
