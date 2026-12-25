import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from scripts.run_intraday_online_paper import (
    BENCHMARK,
    IntradayPaperEngine,
    OpenAlgoMinuteFeed,
    _process_book_bar,
    new_book,
    normalize_minute_bars,
)


INDIA = ZoneInfo("Asia/Kolkata")


def bars(index, close_values=None):
    closes = close_values or [100.0] * len(index)
    return pd.DataFrame(
        {
            "open": [100.0] * len(index),
            "high": [112.0] * len(index),
            "low": [99.0] * len(index),
            "close": closes,
            "volume": [10_000] * len(index),
        },
        index=index,
    )


class IntradayOnlinePaperTests(unittest.TestCase):
    def test_minute_bar_normalization_converts_timezone_to_ist(self):
        source = bars(pd.DatetimeIndex(["2025-01-06 03:45:00"], tz="UTC"))

        normalized = normalize_minute_bars(source, "TEST")

        self.assertEqual(normalized.index[0], pd.Timestamp("2025-01-06 09:15:00"))

    def test_paper_entry_uses_live_quote_then_exits_after_five_completed_bars(self):
        with tempfile.TemporaryDirectory() as directory:
            engine = IntradayPaperEngine(
                ["TEST"],
                state_path=Path(directory) / "state.joblib",
                events_path=Path(directory) / "events.jsonl",
                report_dir=Path(directory) / "reports",
            )
            book = engine.state["books"]["online"]
            book["pending_entries"].append({
                "symbol": "TEST",
                "model": "online",
                "signal_time": "2025-01-06T09:15:00",
                "signal_bar": 0,
                "probability": 0.8,
            })
            result = engine.execute_pending_entries(
                {"TEST": {"price": 101.0}},
                datetime(2025, 1, 6, 9, 16, tzinfo=INDIA),
            )
            self.assertEqual(result["filled"], 1)
            self.assertEqual(book["positions"]["TEST"]["entry_price"], 101.0)
            self.assertEqual(book["positions"]["TEST"]["bars_held"], 0)

            marks = {"TEST": 100.0}
            for count in range(1, 6):
                events = _process_book_bar(
                    book,
                    "TEST",
                    count,
                    pd.Timestamp("2025-01-06 09:15") + pd.Timedelta(minutes=count),
                    {"open": 100.0, "close": 110.0},
                    marks,
                )
                if count == 1:
                    self.assertIn("TEST", book["positions"])
                if count == 5:
                    self.assertNotIn("TEST", book["positions"])
                    self.assertEqual(len(book["closed_trades"]), 1)
                    self.assertGreater(book["closed_trades"][0]["net_pnl"], 0)
                    self.assertTrue(any(event["type"] == "paper_exit" for event in events))

    def test_openalgo_quote_response_is_used_for_simulated_entry(self):
        response = Mock()
        response.json.return_value = {
            "status": "success",
            "data": {"ltp": 102.5},
        }
        with patch("requests.post", return_value=response) as post:
            feed = OpenAlgoMinuteFeed(
                api_key="test-key",
                base_url="http://localhost:5000",
            )
            quotes = feed.fetch_quotes(
                ["TEST"],
                datetime(2025, 1, 6, 9, 16, tzinfo=INDIA),
            )

        self.assertEqual(quotes["TEST"]["price"], 102.5)
        post.assert_called_once_with(
            "http://localhost:5000/api/v1/quotes",
            json={
                "apikey": "test-key",
                "symbol": "TEST",
                "exchange": "NSE",
            },
            timeout=5,
        )

    def test_paper_intent_without_quote_is_cancelled_not_carried_forward(self):
        with tempfile.TemporaryDirectory() as directory:
            engine = IntradayPaperEngine(
                ["TEST"],
                state_path=Path(directory) / "state.joblib",
                events_path=Path(directory) / "events.jsonl",
                report_dir=Path(directory) / "reports",
            )
            engine.state["books"]["online"]["pending_entries"].append({
                "symbol": "TEST",
                "model": "online",
                "signal_time": "2025-01-06T09:15:00",
                "probability": 0.8,
            })

            result = engine.execute_pending_entries(
                {},
                datetime(2025, 1, 6, 9, 16, tzinfo=INDIA),
            )

        self.assertEqual(result, {"filled": 0, "cancelled": 1})
        self.assertEqual(engine.state["books"]["online"]["positions"], {})
        self.assertEqual(engine.state["books"]["online"]["pending_entries"], [])
        self.assertEqual(engine.state["books"]["online"]["skipped"]["quote_missing"], 1)

    def test_matured_outcome_updates_online_model_once_and_keeps_frozen_copy(self):
        with tempfile.TemporaryDirectory() as directory:
            engine = IntradayPaperEngine(
                ["TEST"],
                state_path=Path(directory) / "state.joblib",
                events_path=Path(directory) / "events.jsonl",
                report_dir=Path(directory) / "reports",
            )
            with patch("scripts.run_intraday_online_paper.WARMUP_SAMPLES", 4):
                samples = [
                    {"features": [float(i + j) for j in range(23)], "target": i % 2}
                    for i in range(4)
                ]
                engine._learn(samples, pd.Timestamp("2025-01-06 10:00"))
                self.assertTrue(engine.state["model_ready"])
                frozen_before = engine.state["frozen_model"].coef_.copy()
                online_before = engine.state["online_model"].coef_.copy()

                engine._learn(
                    [{"features": [100.0] * 23, "target": 1}],
                    pd.Timestamp("2025-01-06 10:01"),
                )

            np.testing.assert_array_equal(
                engine.state["frozen_model"].coef_,
                frozen_before,
            )
            self.assertFalse(
                np.array_equal(engine.state["online_model"].coef_, online_before)
            )
            self.assertEqual(engine.state["trained_samples"], 5)

    def test_minute_feed_requires_explicit_live_provider_credentials(self):
        with patch.dict(
            "os.environ",
            {"OPENALGO_API_KEY": "", "OPENALGO_KEY": ""},
            clear=False,
        ):
            with self.assertRaisesRegex(RuntimeError, "OPENALGO_API_KEY"):
                OpenAlgoMinuteFeed()

    def test_signals_that_cannot_finish_their_horizon_before_close_are_suppressed(self):
        with tempfile.TemporaryDirectory() as directory:
            engine = IntradayPaperEngine(
                ["TEST"],
                state_path=Path(directory) / "state.joblib",
                events_path=Path(directory) / "events.jsonl",
                report_dir=Path(directory) / "reports",
            )

            events = engine._record_decision(
                "TEST",
                pd.Timestamp("2025-01-06 15:25"),
                300,
                {"open": 100.0, "close": 100.0},
                None,
            )

        self.assertEqual(events[0]["type"], "prediction_suppressed")
        self.assertEqual(engine.state["pending_labels"], [])
        self.assertEqual(engine.state["books"]["online"]["pending_entries"], [])

    def test_stale_minute_feed_blocks_new_decisions(self):
        with tempfile.TemporaryDirectory() as directory:
            engine = IntradayPaperEngine(
                ["TEST"],
                state_path=Path(directory) / "state.joblib",
                events_path=Path(directory) / "events.jsonl",
                report_dir=Path(directory) / "reports",
            )
            previous = pd.date_range("2025-01-03 15:25", periods=5, freq="min")
            engine.bootstrap({
                "TEST": bars(previous),
                BENCHMARK: bars(previous),
            })
            stale = pd.date_range("2025-01-06 09:15", periods=3, freq="min")

            result = engine.ingest(
                {"TEST": bars(stale), BENCHMARK: bars(stale)},
                now=datetime(2025, 1, 6, 10, 0, tzinfo=INDIA),
            )

        self.assertEqual(result["status"], "stale_feed_blocked")
        self.assertEqual(result["processed_bars"], 0)

    def test_ingest_builds_pattern_features_and_records_live_outcome_sample(self):
        with tempfile.TemporaryDirectory() as directory:
            engine = IntradayPaperEngine(
                ["TEST"],
                state_path=Path(directory) / "state.joblib",
                events_path=Path(directory) / "events.jsonl",
                report_dir=Path(directory) / "reports",
            )
            previous = pd.date_range("2025-01-03 15:20", periods=2, freq="min")
            engine.bootstrap({
                "TEST": bars(previous),
                BENCHMARK: bars(previous),
            })
            live = pd.date_range("2025-01-06 09:15", periods=45, freq="min")
            index = previous.append(live)
            closes = [100.0, 100.1, *[100.2 + i * 0.1 for i in range(len(live))]]

            result = engine.ingest(
                {
                    "TEST": bars(index, closes),
                    BENCHMARK: bars(index, closes),
                },
                now=datetime(2025, 1, 6, 10, 0, tzinfo=INDIA),
            )

        self.assertEqual(result["status"], "updated")
        self.assertGreater(result["processed_bars"], 0)
        self.assertEqual(engine.state["pending_labels"][-1]["symbol"], "TEST")


if __name__ == "__main__":
    unittest.main()
