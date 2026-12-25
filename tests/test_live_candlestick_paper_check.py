import unittest
from datetime import datetime
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from scripts.live_candlestick_paper_check import (
    completed_daily_bars,
    run_paper_scan,
    size_paper_candidate,
)


INDIA = ZoneInfo("Asia/Kolkata")


def make_daily_bars(end="2026-12-24", rows=140):
    rng = np.random.default_rng(83)
    close = 1000 * np.cumprod(1 + rng.normal(0.0002, 0.01, rows))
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


class PaperOnlyPredictor:
    def predict(self, _bars, symbol=""):
        return {
            "symbol": symbol,
            "action": "HOLD",
            "candidate_action": "BUY",
            "paper_eligible": False,
            "confidence": 0.99,
        }


class LivePaperCheckTests(unittest.TestCase):
    def test_incomplete_current_session_bar_is_excluded(self):
        bars = make_daily_bars(end="2026-12-25")
        now = datetime(2026, 12, 25, 11, 59, tzinfo=INDIA)

        completed = completed_daily_bars(bars, now)

        self.assertEqual(completed.index[-1].date().isoformat(), "2026-12-24")

    def test_model_without_paper_eligibility_cannot_spend_100k(self):
        report = run_paper_scan(
            ["TEST"],
            100_000,
            PaperOnlyPredictor(),
            history_provider=lambda _symbol: make_daily_bars(),
            now=datetime(2026, 12, 25, 11, 59, tzinfo=INDIA),
        )

        self.assertEqual(report["capital_inr"], 100_000)
        self.assertEqual(report["cash_remaining_inr"], 100_000)
        self.assertEqual(report["order_intents"], [])
        self.assertFalse(report["broker_order_submitted"])
        self.assertFalse(report["exchange_holiday_calendar_checked"])
        self.assertIn("holiday not verified", report["market_session_status"])

    def test_paper_size_respects_risk_cash_and_position_caps(self):
        sizing = size_paper_candidate(
            capital=100_000,
            reference_price=1000,
            atr14_pct=0.02,
        )

        self.assertEqual(sizing["risk_budget"], 500)
        self.assertLessEqual(sizing["notional"], 10_000)
        self.assertGreaterEqual(sizing["cash_after_hypothetical_entry"], 0)
        self.assertLessEqual(
            sizing["quantity"] * sizing["stop_distance"],
            sizing["risk_budget"],
        )


if __name__ == "__main__":
    unittest.main()
