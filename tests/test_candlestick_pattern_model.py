import tempfile
import unittest
from pathlib import Path

import numpy as np
import pandas as pd

from src.agents.candlestick_pattern_model import (
    ALL_FEATURES,
    build_labeled_samples,
    build_pattern_features,
    CandlestickPatternPredictor,
)
from scripts.train_candlestick_pattern_model import (
    _cluster_edge_ci,
    assign_symbols_by_sector,
    split_samples,
)


def make_ohlcv(rows=140):
    rng = np.random.default_rng(42)
    close = 100 * np.cumprod(1 + rng.normal(0.0002, 0.012, rows))
    open_price = close * (1 + rng.normal(0, 0.006, rows))
    high = np.maximum(open_price, close) * (1 + rng.uniform(0, 0.01, rows))
    low = np.minimum(open_price, close) * (1 - rng.uniform(0, 0.01, rows))
    return pd.DataFrame(
        {
            "open": open_price,
            "high": high,
            "low": low,
            "close": close,
            "volume": rng.integers(10_000, 100_000, rows),
        },
        index=pd.date_range("2020-01-01", periods=rows, freq="B"),
    )


class CandlestickFeatureTests(unittest.TestCase):
    def test_patterns_and_context_are_created_without_future_leakage(self):
        frame = make_ohlcv()
        original_features = build_pattern_features(frame)
        changed = frame.copy()
        changed.iloc[100:, changed.columns.get_indexer(["open", "high", "low", "close"])] *= 1.7
        changed_features = build_pattern_features(changed)

        before_cutoff = original_features.index < frame.index[100]
        np.testing.assert_allclose(
            original_features.loc[before_cutoff, ALL_FEATURES].to_numpy(),
            changed_features.loc[before_cutoff, ALL_FEATURES].to_numpy(),
            equal_nan=True,
        )
        self.assertIn("is_hammer", original_features.columns)
        self.assertIn("relative_volume20", original_features.columns)

    def test_label_uses_next_open_and_five_session_close_after_cost(self):
        frame = make_ohlcv()
        samples = build_labeled_samples(frame, horizon=5, round_trip_cost=0.003)
        date = frame.index[60]
        expected = frame["close"].iloc[65] / frame["open"].iloc[61] - 1 - 0.003
        self.assertAlmostEqual(
            samples.loc[date, "net_forward_return"],
            expected,
        )
        self.assertEqual(samples.loc[date, "entry_date"], frame.index[61])
        self.assertEqual(samples.loc[date, "exit_date"], frame.index[65])

    def test_label_rejects_nonpositive_horizon(self):
        with self.assertRaises(ValueError):
            build_labeled_samples(make_ohlcv(), horizon=0)

    def test_split_purges_forward_labels_that_cross_boundary(self):
        symbol_splits = assign_symbols_by_sector(
            {"A": "IT", "B": "IT", "C": "IT"}
        )
        train_symbol = next(
            symbol for symbol, split in symbol_splits.items() if split == "train"
        )
        samples = pd.DataFrame({
            "symbol": [train_symbol, train_symbol],
            "sector": ["IT", "IT"],
            "signal_date": pd.to_datetime(["2018-12-20", "2018-12-27"]),
            "exit_date": pd.to_datetime(["2018-12-28", "2019-01-04"]),
        })
        train = split_samples(samples, "train")
        self.assertEqual(len(train), 1)
        self.assertEqual(train.iloc[0]["signal_date"], pd.Timestamp("2018-12-20"))

    def test_sector_groups_are_disjoint_and_balanced_where_possible(self):
        sector_by_symbol = {
            "IT1": "IT",
            "IT2": "IT",
            "IT3": "IT",
            "IT4": "IT",
            "BANK1": "BANKING",
            "BANK2": "BANKING",
        }
        split = assign_symbols_by_sector(sector_by_symbol)
        groups = {
            name: {symbol for symbol, assigned in split.items() if assigned == name}
            for name in ("train", "validation", "test")
        }

        self.assertFalse(groups["train"] & groups["validation"])
        self.assertFalse(groups["train"] & groups["test"])
        self.assertFalse(groups["validation"] & groups["test"])
        self.assertEqual(
            sum(split[symbol] == "train" for symbol in ("IT1", "IT2", "IT3", "IT4")),
            2,
        )
        self.assertEqual(
            sum(split[symbol] == "validation" for symbol in ("IT1", "IT2", "IT3", "IT4")),
            1,
        )
        self.assertEqual(
            sum(split[symbol] == "test" for symbol in ("IT1", "IT2", "IT3", "IT4")),
            1,
        )
        self.assertEqual(
            sum(split[symbol] == "train" for symbol in ("BANK1", "BANK2")),
            1,
        )

    def test_cluster_interval_tracks_pooled_edge_not_unweighted_clusters(self):
        samples = pd.DataFrame(
            {
                "symbol": ["A"] * 1000 + ["B"] * 2,
                "signal_date": pd.to_datetime(
                    ["2024-01-02"] * 1000 + ["2024-01-02"] * 2
                ),
                "net_forward_return": [-0.1] * 900 + [0.8] * 100
                + [1.0, -1.0],
            }
        )
        selected = np.array([True] * 900 + [False] * 100 + [True, False])
        interval = _cluster_edge_ci(samples, selected, seed=7, bootstrap_samples=2000)
        pooled_edge = (
            samples.loc[selected, "net_forward_return"].mean()
            - samples["net_forward_return"].mean()
        )
        self.assertLess(pooled_edge, 0)
        self.assertLess(interval[0], 0)

    def test_research_only_artifact_does_not_emit_actionable_buy(self):
        from sklearn.linear_model import LogisticRegression
        import joblib

        model = LogisticRegression()
        model.fit(
            pd.DataFrame(np.zeros((2, len(ALL_FEATURES))), columns=ALL_FEATURES),
            np.array([0, 1]),
        )
        artifact = {
            "model": model,
            "feature_names": list(ALL_FEATURES),
            "threshold": 0.0,
            "paper_eligible": False,
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "model.joblib"
            joblib.dump(artifact, path)
            predictor = CandlestickPatternPredictor(path)
            result = predictor.predict(make_ohlcv(), symbol="TEST")

        self.assertEqual(result["candidate_action"], "BUY")
        self.assertEqual(result["action"], "HOLD")
        self.assertEqual(result["signal"], 0)


if __name__ == "__main__":
    unittest.main()
