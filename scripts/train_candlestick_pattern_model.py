"""Build, train, and chronologically test a daily candlestick pattern model.

Run after downloading OHLCV history with scripts/historical_titan_backtest.py:
    python scripts/train_candlestick_pattern_model.py
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.agents.candlestick_pattern_model import (  # noqa: E402
    ALL_FEATURES,
    CANDLE_FEATURES,
    CONTEXT_FEATURES,
    build_labeled_samples,
)

DATA_DIR = ROOT / "data" / "raw" / "historical_nse_daily_2010_2026"
PRICE_DIR = DATA_DIR / "prices"
MANIFEST_PATH = DATA_DIR / "manifest.json"
SECTOR_MAP_PATH = DATA_DIR / "sector_map.json"
SAMPLE_PATH = ROOT / "data" / "training_data" / "candlestick_samples.csv.gz"
REPORT_PATH = ROOT / "data" / "backtests" / "candlestick_pattern_report.json"
MODEL_PATH = ROOT / "models" / "candlestick_pattern_model.joblib"

HORIZON_BARS = 5
ROUND_TRIP_COST = 0.003
THRESHOLDS = tuple(float(value) for value in np.arange(0.50, 0.86, 0.05))
MIN_VALIDATION_SIGNALS = 100
RANDOM_SEED = 20261225
SYMBOL_SPLIT_SEED = 20261226
TUNING_GRID = (
    {"learning_rate": 0.03, "max_leaf_nodes": 7},
    {"learning_rate": 0.03, "max_leaf_nodes": 15},
    {"learning_rate": 0.06, "max_leaf_nodes": 7},
    {"learning_rate": 0.06, "max_leaf_nodes": 15},
)
SPLITS = (
    ("train", "2010-01-01", "2019-01-01"),
    # 2019 is reserved for selecting the universe, not fitting or tuning.
    ("validation", "2020-01-01", "2023-01-01"),
    ("test", "2023-01-01", "2027-01-01"),
)

logger = logging.getLogger("CandlestickTraining")


def _safe_symbol_file(symbol: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", symbol.upper())


def load_sector_map(symbols: Sequence[str]) -> Dict[str, str]:
    if SECTOR_MAP_PATH.exists():
        snapshot = json.loads(SECTOR_MAP_PATH.read_text(encoding="utf-8"))
        mapping = snapshot.get("symbols", {})
        missing = sorted(set(symbols) - set(mapping))
        if missing:
            raise ValueError(f"Sector snapshot missing symbols: {missing}")
        return {symbol: str(mapping[symbol]) for symbol in symbols}

    from src.data.universe import get_sector_map

    current_mapping = get_sector_map()
    mapping = {
        symbol: str(current_mapping.get(symbol, "OTHER") or "OTHER")
        for symbol in symbols
    }
    snapshot = {
        "source": "current NSE-derived broad-sector mapping",
        "classification_date": datetime.now().date().isoformat(),
        "symbols": mapping,
        "warning": "Current classifications are not point-in-time historical sector data.",
    }
    SECTOR_MAP_PATH.parent.mkdir(parents=True, exist_ok=True)
    SECTOR_MAP_PATH.write_text(json.dumps(snapshot, indent=2), encoding="utf-8")
    return mapping


def assign_symbols_by_sector(
    sector_by_symbol: Mapping[str, str],
    seed: int = SYMBOL_SPLIT_SEED,
) -> Dict[str, str]:
    """Assign disjoint symbols to 50/25/25 train/validation/test groups."""
    by_sector: Dict[str, List[str]] = {}
    for symbol, sector in sector_by_symbol.items():
        by_sector.setdefault(str(sector or "OTHER"), []).append(str(symbol))

    assigned: Dict[str, str] = {}
    totals = {"train": 0, "validation": 0, "test": 0}
    weights = {"train": 0.50, "validation": 0.25, "test": 0.25}
    for sector_index, (sector, sector_symbols) in enumerate(sorted(by_sector.items())):
        ordered = sorted(sector_symbols)
        sector_seed = seed + sum((index + 1) * ord(char) for index, char in enumerate(sector))
        rng = np.random.default_rng(sector_seed)
        shuffled = [ordered[index] for index in rng.permutation(len(ordered))]
        count = len(shuffled)

        if count == 1:
            allocation = {"train": 1, "validation": 0, "test": 0}
        elif count == 2:
            heldout = "validation" if totals["validation"] <= totals["test"] else "test"
            allocation = {"train": 1, "validation": 0, "test": 0}
            allocation[heldout] = 1
        elif count == 3:
            allocation = {"train": 1, "validation": 1, "test": 1}
        else:
            exact = {name: count * weight for name, weight in weights.items()}
            allocation = {name: int(np.floor(value)) for name, value in exact.items()}
            remainder = count - sum(allocation.values())
            priority = {name: exact[name] - allocation[name] for name in weights}
            while remainder:
                tied = [
                    name for name in weights
                    if priority[name] == max(priority.values())
                ]
                tied.sort(key=lambda name: (totals[name] / weights[name], name))
                chosen = tied[0]
                allocation[chosen] += 1
                priority[chosen] = -1
                remainder -= 1

        offset = 0
        for name in ("train", "validation", "test"):
            group_symbols = shuffled[offset:offset + allocation[name]]
            offset += allocation[name]
            totals[name] += len(group_symbols)
            for symbol in group_symbols:
                assigned[symbol] = name
        if offset != count:
            raise AssertionError(f"Sector split did not assign all symbols in {sector}")

    if set(assigned) != set(sector_by_symbol):
        raise AssertionError("Sector split did not assign the complete symbol universe")
    return assigned


def load_samples() -> pd.DataFrame:
    if not MANIFEST_PATH.exists():
        raise FileNotFoundError(
            f"Historical-data manifest missing: {MANIFEST_PATH}. "
            "Run scripts/historical_titan_backtest.py first."
        )
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    sector_map = load_sector_map(manifest["symbols"])
    sample_frames = []
    missing = []

    for symbol in manifest["symbols"]:
        path = PRICE_DIR / f"{_safe_symbol_file(symbol)}.csv"
        if not path.exists():
            missing.append(symbol)
            continue
        prices = pd.read_csv(path, index_col="date", parse_dates=["date"])
        samples = build_labeled_samples(
            prices,
            horizon=HORIZON_BARS,
            round_trip_cost=ROUND_TRIP_COST,
        )
        samples.insert(0, "symbol", symbol)
        samples.insert(1, "sector", sector_map[symbol])
        samples.insert(2, "signal_date", samples.index)
        sample_frames.append(samples.reset_index(drop=True))

    if missing:
        raise FileNotFoundError(f"Missing OHLCV files for symbols: {missing[:20]}")
    if not sample_frames:
        raise ValueError("No labeled candlestick samples could be built.")

    all_samples = pd.concat(sample_frames, ignore_index=True)
    all_samples["signal_date"] = pd.to_datetime(all_samples["signal_date"])
    all_samples["entry_date"] = pd.to_datetime(all_samples["entry_date"])
    all_samples["exit_date"] = pd.to_datetime(all_samples["exit_date"])
    all_samples = all_samples.replace([np.inf, -np.inf], np.nan)
    all_samples = all_samples.dropna(
        subset=list(ALL_FEATURES) + ["net_forward_return", "target"]
    )
    all_samples["target"] = all_samples["target"].astype("int8")

    SAMPLE_PATH.parent.mkdir(parents=True, exist_ok=True)
    all_samples.to_csv(SAMPLE_PATH, index=False, compression="gzip")
    logger.info("Wrote %d labeled samples to %s", len(all_samples), SAMPLE_PATH)
    return all_samples


def split_samples(samples: pd.DataFrame, name: str) -> pd.DataFrame:
    split = next((item for item in SPLITS if item[0] == name), None)
    if split is None:
        raise ValueError(f"Unknown split: {name}")
    _, start, end = split
    start_date = pd.Timestamp(start)
    end_date = pd.Timestamp(end)
    symbol_sectors = (
        samples.loc[:, ["symbol", "sector"]]
        .drop_duplicates()
        .set_index("symbol")["sector"]
        .to_dict()
    )
    symbol_splits = assign_symbols_by_sector(symbol_sectors)
    # Purge labels whose forward holding period crosses the split boundary.
    selected = samples.loc[
        (samples["symbol"].map(symbol_splits) == name)
        & (samples["signal_date"] >= start_date)
        & (samples["signal_date"] < end_date)
        & (samples["exit_date"] < end_date)
    ]
    return selected.reset_index(drop=True)


def _cluster_edge_ci(
    samples: pd.DataFrame,
    selected: np.ndarray,
    seed: int,
    bootstrap_samples: int = 1000,
) -> Optional[List[float]]:
    if not selected.any():
        return None

    grouped = samples.assign(_year=samples["signal_date"].dt.year)
    selected_series = pd.Series(selected, index=grouped.index)
    selected_sums = []
    selected_counts = []
    baseline_sums = []
    baseline_counts = []
    for _key, cluster in grouped.groupby(["symbol", "_year"], sort=False):
        selected_returns = cluster.loc[
            selected_series.loc[cluster.index].to_numpy(),
            "net_forward_return",
        ]
        selected_sums.append(float(selected_returns.sum()))
        selected_counts.append(len(selected_returns))
        baseline_sums.append(float(cluster["net_forward_return"].sum()))
        baseline_counts.append(len(cluster))

    nonempty_clusters = len(baseline_counts)
    if nonempty_clusters < 2:
        return None

    rng = np.random.default_rng(seed)
    cluster_draws = rng.integers(
        0, nonempty_clusters, size=(bootstrap_samples, nonempty_clusters)
    )
    signal_sums = np.asarray(selected_sums)[cluster_draws].sum(axis=1)
    signal_counts = np.asarray(selected_counts)[cluster_draws].sum(axis=1)
    all_sums = np.asarray(baseline_sums)[cluster_draws].sum(axis=1)
    all_counts = np.asarray(baseline_counts)[cluster_draws].sum(axis=1)
    valid = signal_counts > 0
    edges = signal_sums[valid] / signal_counts[valid] - all_sums[valid] / all_counts[valid]
    if not len(edges):
        return None
    return [float(np.quantile(edges, 0.025)), float(np.quantile(edges, 0.975))]


def evaluate_predictions(
    samples: pd.DataFrame,
    probabilities: np.ndarray,
    threshold: float,
    seed: int,
) -> Dict[str, Any]:
    from sklearn.metrics import (
        accuracy_score,
        brier_score_loss,
        f1_score,
        precision_score,
        recall_score,
        roc_auc_score,
    )

    labels = samples["target"].to_numpy(dtype=np.int8)
    returns = samples["net_forward_return"].to_numpy(dtype=float)
    selected = probabilities >= threshold
    selected_returns = returns[selected]
    base_mean = float(returns.mean()) if len(returns) else None
    selected_mean = float(selected_returns.mean()) if len(selected_returns) else None

    auc = None
    if len(np.unique(labels)) == 2:
        auc = float(roc_auc_score(labels, probabilities))

    prediction = selected.astype(np.int8)
    result = {
        "samples": int(len(samples)),
        "positive_label_rate": float(labels.mean()) if len(labels) else None,
        "threshold": float(threshold),
        "signals": int(selected.sum()),
        "precision": float(precision_score(labels, prediction, zero_division=0)),
        "recall": float(recall_score(labels, prediction, zero_division=0)),
        "f1": float(f1_score(labels, prediction, zero_division=0)),
        "accuracy": float(accuracy_score(labels, prediction)),
        "roc_auc": auc,
        "brier_score": float(brier_score_loss(labels, probabilities)),
        "mean_selected_net_return": selected_mean,
        "mean_all_days_net_return": base_mean,
        "edge_vs_all_days": (
            float(selected_mean - base_mean)
            if selected_mean is not None and base_mean is not None else None
        ),
        "cluster_bootstrap_95pct_edge_ci": _cluster_edge_ci(
            samples, selected, seed
        ),
    }
    return result


def select_validation_threshold(
    validation: pd.DataFrame,
    probabilities: np.ndarray,
    seed: int,
) -> Tuple[float, Dict[str, Any], List[Dict[str, Any]]]:
    evaluations = [
        {
            "threshold": threshold,
            **evaluate_predictions(validation, probabilities, threshold, seed + index),
        }
        for index, threshold in enumerate(THRESHOLDS)
    ]
    eligible = [
        item for item in evaluations
        if item["signals"] >= MIN_VALIDATION_SIGNALS
    ]
    if not eligible:
        threshold = 0.50
        chosen = evaluate_predictions(validation, probabilities, threshold, seed)
    else:
        # Choose on validation only. The test period is never used for threshold selection.
        eligible.sort(
            key=lambda item: (
                item["cluster_bootstrap_95pct_edge_ci"][0]
                if item["cluster_bootstrap_95pct_edge_ci"] else -float("inf"),
                item["edge_vs_all_days"] if item["edge_vs_all_days"] is not None else -float("inf"),
            ),
            reverse=True,
        )
        chosen = eligible[0]
        threshold = float(chosen["threshold"])
    return threshold, chosen, evaluations


def _new_classifier(parameters: Dict[str, Any]):
    from sklearn.ensemble import HistGradientBoostingClassifier

    return HistGradientBoostingClassifier(
        learning_rate=parameters["learning_rate"],
        max_iter=120,
        max_leaf_nodes=parameters["max_leaf_nodes"],
        min_samples_leaf=100,
        l2_regularization=1.0,
        early_stopping=False,
        random_state=RANDOM_SEED,
    )


def _tune_hyperparameters(
    name: str,
    feature_names: Sequence[str],
    train: pd.DataFrame,
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    tune_start = pd.Timestamp("2017-01-01")
    tune_end = pd.Timestamp("2019-01-01")
    fit_samples = train.loc[
        (train["signal_date"] < tune_start)
        & (train["exit_date"] < tune_start)
    ].reset_index(drop=True)
    tune_samples = train.loc[
        (train["signal_date"] >= tune_start)
        & (train["signal_date"] < tune_end)
        & (train["exit_date"] < tune_end)
    ].reset_index(drop=True)
    if (
        fit_samples.empty
        or tune_samples.empty
        or fit_samples["target"].nunique() != 2
        or tune_samples["target"].nunique() != 2
    ):
        raise ValueError(f"{name}: insufficient purged data for internal tuning split")

    evaluations = []
    for candidate_index, parameters in enumerate(TUNING_GRID):
        model = _new_classifier(parameters)
        model.fit(
            fit_samples.loc[:, list(feature_names)],
            fit_samples["target"].to_numpy(dtype=np.int8),
        )
        probabilities = model.predict_proba(
            tune_samples.loc[:, list(feature_names)]
        )[:, 1]
        metrics = evaluate_predictions(
            tune_samples,
            probabilities,
            threshold=0.50,
            seed=RANDOM_SEED + candidate_index,
        )
        evaluations.append({"parameters": parameters, "metrics": metrics})

    evaluations.sort(
        key=lambda item: (
            item["metrics"]["cluster_bootstrap_95pct_edge_ci"][0]
            if item["metrics"]["cluster_bootstrap_95pct_edge_ci"] else -float("inf"),
            item["metrics"]["edge_vs_all_days"]
            if item["metrics"]["edge_vs_all_days"] is not None else -float("inf"),
            item["metrics"]["roc_auc"]
            if item["metrics"]["roc_auc"] is not None else -float("inf"),
        ),
        reverse=True,
    )
    return evaluations[0]["parameters"], evaluations


def _fit_variant(
    name: str,
    feature_names: Sequence[str],
    train: pd.DataFrame,
    validation: pd.DataFrame,
) -> Dict[str, Any]:
    parameters, tuning_results = _tune_hyperparameters(
        name, feature_names, train
    )
    model = _new_classifier(parameters)
    x_train = train.loc[:, list(feature_names)]
    y_train = train["target"].to_numpy(dtype=np.int8)
    if len(np.unique(y_train)) != 2:
        raise ValueError(f"{name}: training data must contain both target classes")

    model.fit(x_train, y_train)
    probabilities = model.predict_proba(validation.loc[:, list(feature_names)])[:, 1]
    threshold, selected_metrics, threshold_results = select_validation_threshold(
        validation,
        probabilities,
        RANDOM_SEED + len(feature_names),
    )
    return {
        "name": name,
        "feature_names": list(feature_names),
        "model": model,
        "parameters": parameters,
        "tuning_results": tuning_results,
        "validation_probabilities": probabilities,
        "threshold": threshold,
        "validation_metrics": selected_metrics,
        "threshold_grid": threshold_results,
    }


def _yearly_metrics(
    test: pd.DataFrame,
    probabilities: np.ndarray,
    threshold: float,
) -> Dict[str, Any]:
    results = {}
    years = sorted(test["signal_date"].dt.year.unique())
    for year in years:
        mask = test["signal_date"].dt.year.eq(year).to_numpy()
        results[str(year)] = evaluate_predictions(
            test.loc[mask].reset_index(drop=True),
            probabilities[mask],
            threshold,
            RANDOM_SEED + int(year),
        )
    return results


def train_and_evaluate() -> Dict[str, Any]:
    samples = load_samples()
    train = split_samples(samples, "train")
    validation = split_samples(samples, "validation")
    test = split_samples(samples, "test")
    symbol_sectors = (
        samples.loc[:, ["symbol", "sector"]]
        .drop_duplicates()
        .set_index("symbol")["sector"]
        .to_dict()
    )
    symbol_splits = assign_symbols_by_sector(symbol_sectors)
    sector_split_counts: Dict[str, Dict[str, int]] = {}
    for symbol, sector in symbol_sectors.items():
        counts = sector_split_counts.setdefault(
            sector, {"train": 0, "validation": 0, "test": 0}
        )
        counts[symbol_splits[symbol]] += 1
    for name, split in (("train", train), ("validation", validation), ("test", test)):
        if split.empty or split["target"].nunique() != 2:
            raise ValueError(f"{name} split is empty or contains only one target class")
        logger.info(
            "%s: %d samples, %d symbols, %.1f%% positive target",
            name,
            len(split),
            split["symbol"].nunique(),
            split["target"].mean() * 100,
        )

    variants = [
        ("pattern_only", CANDLE_FEATURES),
        ("context_only", CONTEXT_FEATURES),
        ("pattern_plus_context", ALL_FEATURES),
    ]
    fitted = {
        name: _fit_variant(name, feature_names, train, validation)
        for name, feature_names in variants
    }

    pattern_validation = fitted["pattern_plus_context"]["validation_metrics"]
    context_validation = fitted["context_only"]["validation_metrics"]
    threshold = fitted["pattern_plus_context"]["threshold"]
    candidate = fitted["pattern_plus_context"]["model"]
    test_probabilities = candidate.predict_proba(
        test.loc[:, ALL_FEATURES]
    )[:, 1]
    test_metrics = evaluate_predictions(
        test, test_probabilities, threshold, RANDOM_SEED + 100
    )
    yearly_test = _yearly_metrics(test, test_probabilities, threshold)

    validation_ci = pattern_validation["cluster_bootstrap_95pct_edge_ci"]
    test_ci = test_metrics["cluster_bootstrap_95pct_edge_ci"]
    validation_supported = bool(
        pattern_validation["edge_vs_all_days"] is not None
        and pattern_validation["edge_vs_all_days"] > 0
        and validation_ci
        and validation_ci[0] > 0
        and pattern_validation["edge_vs_all_days"]
        > (context_validation["edge_vs_all_days"] or 0)
    )
    test_supported = bool(
        test_metrics["edge_vs_all_days"] is not None
        and test_metrics["edge_vs_all_days"] > 0
        and test_ci
        and test_ci[0] > 0
    )
    # The previously supplied strategy review already examined 2023-2026.
    pristine_holdout = False
    paper_eligible = validation_supported and test_supported and pristine_holdout

    MODEL_PATH.parent.mkdir(parents=True, exist_ok=True)
    import joblib

    research_variants = {
        name: {
            "model": result["model"],
            "feature_names": result["feature_names"],
            "threshold": result["threshold"],
            "selected_hyperparameters": result["parameters"],
        }
        for name, result in fitted.items()
    }
    joblib.dump(
        {
            "model": candidate,
            "feature_names": list(ALL_FEATURES),
            "threshold": threshold,
            "research_variants": research_variants,
            "sector_by_symbol": symbol_sectors,
            "symbol_split": symbol_splits,
            "symbol_split_seed": SYMBOL_SPLIT_SEED,
            "label_horizon_bars": HORIZON_BARS,
            "round_trip_cost": ROUND_TRIP_COST,
            "paper_eligible": paper_eligible,
            "trained_at": datetime.now().isoformat(),
            "scikit_learn_version": __import__("sklearn").__version__,
        },
        MODEL_PATH,
    )

    variant_report = {}
    for name, result in fitted.items():
        variant_report[name] = {
            "feature_count": len(result["feature_names"]),
            "selected_hyperparameters": result["parameters"],
            "internal_tuning_period": ["2017-01-01", "2019-01-01"],
            "internal_tuning_results": result["tuning_results"],
            "validation_metrics": result["validation_metrics"],
            "validation_threshold_grid": result["threshold_grid"],
        }

    report = {
        "created_at": datetime.now().isoformat(),
        "data_source": "Yahoo Finance adjusted daily OHLCV",
        "data_manifest": str(MANIFEST_PATH.relative_to(ROOT)),
        "dataset_path": str(SAMPLE_PATH.relative_to(ROOT)),
        "sector_snapshot": str(SECTOR_MAP_PATH.relative_to(ROOT)),
        "symbol_split_seed": SYMBOL_SPLIT_SEED,
        "symbols_by_split": {
            split_name: sorted(
                symbol for symbol, assigned_split in symbol_splits.items()
                if assigned_split == split_name
            )
            for split_name in ("train", "validation", "test")
        },
        "sector_split_counts": sector_split_counts,
        "symbol_split_policy": (
            "Disjoint symbols stratified by broad sector; target 50% train, "
            "25% validation, 25% test. For sectors with fewer than three symbols, "
            "validation and test cannot both contain a distinct symbol."
        ),
        "model_path": str(MODEL_PATH.relative_to(ROOT)),
        "label": (
            f"next-open to close after {HORIZON_BARS} sessions; "
            f"positive net return after {ROUND_TRIP_COST:.2%} round-trip cost"
        ),
        "splits": {
            "train": ["2010-01-01", "2019-01-01"],
            "universe_selection_only": ["2019-01-01", "2020-01-01"],
            "validation": ["2020-01-01", "2023-01-01"],
            "test": ["2023-01-01", "2027-01-01"],
            "boundary_policy": "Forward labels crossing split end are purged.",
        },
        "sample_counts": {
            "train": int(len(train)),
            "validation": int(len(validation)),
            "test": int(len(test)),
        },
        "validation_variants": variant_report,
        "candlestick_plus_context_test": test_metrics,
        "candlestick_plus_context_test_by_year": yearly_test,
        "paper_eligible": paper_eligible,
        "validation_edge_supported_and_beats_context": validation_supported,
        "test_edge_cluster_ci_positive": test_supported,
        "test_period_is_pristine": pristine_holdout,
        "warnings": [
            "Patterns are derived from OHLCV; Yahoo Finance does not supply ground-truth pattern labels.",
            "The default stock universe is selected from current NIFTY 500 members and has survivorship bias.",
            "Sector stratification uses a snapshot of current broad-sector labels, not historical point-in-time sector membership.",
            "Signals overlap; bootstrap uncertainty is clustered by symbol-year, not a portfolio simulation.",
            "2023-2026 was already examined in the prior strategy review, so this is not a virgin holdout.",
            "No taxes, market impact, or liquidity/position limits are modeled.",
            "This artifact is research-only and is not connected to live order execution.",
        ],
    }
    REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    REPORT_PATH.write_text(json.dumps(report, indent=2), encoding="utf-8")
    logger.info("Saved model: %s", MODEL_PATH)
    logger.info("Saved evaluation report: %s", REPORT_PATH)
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    report = train_and_evaluate()
    candidate = report["candlestick_plus_context_test"]
    logger.info(
        "Pattern model test: %d trades, mean net %.3f%%, edge %.3f%%, ROC-AUC %s",
        candidate["signals"],
        (candidate["mean_selected_net_return"] or 0) * 100,
        (candidate["edge_vs_all_days"] or 0) * 100,
        (
            f"{candidate['roc_auc']:.3f}"
            if candidate["roc_auc"] is not None else "n/a"
        ),
    )


if __name__ == "__main__":
    main()
