"""
SolarSense EMS — High-Performance Residential Load Forecaster
=============================================================
Trains, evaluates, and serializes a dual-model LightGBM forecasting bundle
for residential electricity demand in Lahore / urban Pakistan:
1. `point_model`: Regressor with cost-weighted loss (sample_weight=2.0 on LESCO peak
   hours 18:00–22:00) for the MILP battery energy balance.
2. `p90_model`: Quantile regressor (alpha=0.90) providing an upper-bound
   conservative margin for peak-shaving and outage reserve planning.

Key Invariants:
1. Cross-Target Isolation: Uses only calendar, weather (temp, humidity), and strictly causal demand lags (t <= t0).
2. Non-Crossing Invariant: Enforces p90 >= point >= 0.0 kW.
3. Sub-millisecond 24h inference on contiguous NumPy arrays.
"""

from __future__ import annotations

import os
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import joblib
import lightgbm as lgb
import numpy as np
import polars as pl
from sklearn.metrics import mean_absolute_error, r2_score, root_mean_squared_error

from src.data_engineering.feature_store import (
    EMSDataRepository,
    TariffPolicy,
    PKT_TZ,
)

DEFAULT_MODEL_PATH = Path("models/residential_load_lightgbm.joblib")
LEGACY_MODEL_PATH = Path("models/factory_load_lightgbm.joblib")


class ResidentialLoadForecaster:
    """
    Production-grade dual-model inference and training wrapper for Residential Demand.
    """

    def __init__(
        self,
        point_model: Optional[lgb.LGBMRegressor] = None,
        p90_model: Optional[lgb.LGBMRegressor] = None,
        feature_names: Optional[List[str]] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.point_model = point_model
        self.p90_model = p90_model
        self._point_booster = getattr(point_model, "booster_", None) if point_model is not None else None
        self._p90_booster = getattr(p90_model, "booster_", None) if p90_model is not None else None
        self.feature_names = feature_names or []
        self.metadata = metadata or {}

    @classmethod
    def load(cls, path: Union[str, Path] = DEFAULT_MODEL_PATH) -> ResidentialLoadForecaster:
        path = Path(path)
        if not path.exists() and path == DEFAULT_MODEL_PATH and LEGACY_MODEL_PATH.exists():
            path = LEGACY_MODEL_PATH
        if not path.exists():
            raise FileNotFoundError(f"Model artifact not found at '{path}'")
        data = joblib.load(path)
        return cls(
            point_model=data["point_model"],
            p90_model=data["p90_model"],
            feature_names=data["feature_names"],
            metadata=data.get("metadata", {}),
        )

    def save(self, path: Union[str, Path] = DEFAULT_MODEL_PATH) -> None:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        joblib.dump(
            {
                "point_model": self.point_model,
                "p90_model": self.p90_model,
                "feature_names": self.feature_names,
                "metadata": self.metadata,
            },
            path,
            compress=3,
        )

    def predict_24h(self, feature_matrix: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
        """Runs vectorized 24h point and P90 inference with non-crossing guarantee."""
        if self.point_model is None or self.p90_model is None:
            raise RuntimeError("Models must be trained or loaded before running inference.")
        
        X = np.ascontiguousarray(feature_matrix, dtype=np.float64)
        raw_point = (
            self._point_booster.predict(X, num_threads=1)
            if self._point_booster is not None
            else self.point_model.predict(X, num_threads=1)
        )
        raw_p90 = (
            self._p90_booster.predict(X, num_threads=1)
            if self._p90_booster is not None
            else self.p90_model.predict(X, num_threads=1)
        )
        point = np.ascontiguousarray(np.maximum(raw_point, 0.0), dtype=np.float64)
        p90 = np.ascontiguousarray(np.maximum(np.maximum(raw_p90, 0.0), point), dtype=np.float64)
        return point, p90


# Compatibility alias
FactoryLoadForecaster = ResidentialLoadForecaster


def train_residential_load_model(
    repo: Optional[EMSDataRepository] = None,
    save_path: Union[str, Path] = DEFAULT_MODEL_PATH,
    random_state: int = 42,
) -> Tuple[ResidentialLoadForecaster, Dict[str, float]]:
    """Trains point and P90 LightGBM regressors on residential electricity demand."""
    if repo is None:
        repo = EMSDataRepository()

    splits = repo.get_ml_feature_matrix(task="load", purge_hours=24)
    feature_names = list(splits.feature_names)
    policy = TariffPolicy.lesco_a1_residential()

    X_train = splits.train_features.to_numpy().astype(np.float64)
    y_train = splits.train_target.astype(np.float64)
    X_val = splits.val_features.to_numpy().astype(np.float64)
    y_val = splits.val_target.astype(np.float64)
    X_test = splits.test_features.to_numpy().astype(np.float64)
    y_test = splits.test_target.astype(np.float64)

    h_idx = feature_names.index("hour")
    m_idx = feature_names.index("month")

    # Sample weights: 2.0x during LESCO residential peak hours (vectorized)
    hours_train = X_train[:, h_idx].astype(np.int64)
    months_train = X_train[:, m_idx].astype(np.int64)
    is_peak_train = np.zeros(len(y_train), dtype=bool)
    for m in np.unique(months_train):
        peak_hrs = policy.get_peak_hours_for_month(int(m))
        is_peak_train |= (months_train == m) & np.isin(hours_train, peak_hrs)
    sample_weights_train = np.where(is_peak_train, 2.0, 1.0)

    # 1. Point Estimator
    point_model = lgb.LGBMRegressor(
        objective="regression",
        n_estimators=300,
        learning_rate=0.03,
        num_leaves=31,
        min_child_samples=20,
        subsample=0.85,
        colsample_bytree=0.85,
        random_state=random_state,
        n_jobs=-1,
        verbose=-1,
    )
    point_model.fit(
        X_train,
        y_train,
        sample_weight=sample_weights_train,
        eval_set=[(X_val, y_val)],
        callbacks=[lgb.early_stopping(stopping_rounds=30, verbose=False)],
    )

    # 2. P90 Quantile Estimator
    p90_model = lgb.LGBMRegressor(
        objective="quantile",
        alpha=0.90,
        n_estimators=300,
        learning_rate=0.03,
        num_leaves=31,
        min_child_samples=20,
        subsample=0.85,
        colsample_bytree=0.85,
        random_state=random_state,
        n_jobs=-1,
        verbose=-1,
    )
    p90_model.fit(
        X_train,
        y_train,
        eval_set=[(X_val, y_val)],
        callbacks=[lgb.early_stopping(stopping_rounds=30, verbose=False)],
    )

    forecaster = ResidentialLoadForecaster(
        point_model=point_model,
        p90_model=p90_model,
        feature_names=feature_names,
        metadata={"trained_at": datetime.now(PKT_TZ).isoformat()},
    )

    save_path_p = Path(save_path)
    mirror_legacy = save_path_p.resolve() == DEFAULT_MODEL_PATH.resolve()
    forecaster.save(save_path_p)
    # Only mirror to legacy path when saving the active default artifact (keeps staging/tmp runs isolated)
    if mirror_legacy:
        forecaster.save(LEGACY_MODEL_PATH)

    # Evaluate on test set
    y_pred, y_p90 = forecaster.predict_24h(X_test)
    peak_mask = np.array([
        int(h) in policy.get_peak_hours_for_month(int(m))
        for h, m in zip(X_test[:, h_idx], X_test[:, m_idx])
    ])
    peak_window_mae = (
        float(mean_absolute_error(y_test[peak_mask], y_pred[peak_mask]))
        if np.any(peak_mask)
        else 0.0
    )

    # Benchmark 24-hour dual inference latency
    X_24 = np.ascontiguousarray(X_test[:24, :], dtype=np.float64)
    for _ in range(5):
        _ = forecaster.predict_24h(X_24)
    latencies = []
    for _ in range(200):
        t_start = time.perf_counter()
        _ = forecaster.predict_24h(X_24)
        latencies.append((time.perf_counter() - t_start) * 1000.0)
    avg_latency_ms = sum(latencies) / len(latencies)

    metrics = {
        "mae_kw": round(float(mean_absolute_error(y_test, y_pred)), 4),
        "rmse_kw": round(float(root_mean_squared_error(y_test, y_pred)), 4),
        "r2": round(float(r2_score(y_test, y_pred)), 4),
        "peak_window_mae_kw": round(peak_window_mae, 4),
        "p90_coverage": round(float(np.mean(y_test <= y_p90)), 4),
        "avg_24h_inference_latency_ms": round(avg_latency_ms, 4),
    }
    forecaster.metadata["metrics"] = metrics
    forecaster.save(save_path_p)
    if mirror_legacy:
        forecaster.save(LEGACY_MODEL_PATH)
    return forecaster, metrics


if __name__ == "__main__":
    print("=" * 70)
    print("SolarSense EMS — Training LightGBM Residential Load Forecaster")
    print("=" * 70)
    forecaster, metrics = train_residential_load_model()
    print(f"  Holdout Test R² Score      : {metrics['r2']:.4f}")
    print(f"  Holdout Test MAE           : {metrics['mae_kw']:.4f} kW")
    print(f"  Holdout Test RMSE          : {metrics['rmse_kw']:.4f} kW")
    print(f"  LESCO Peak-Window MAE      : {metrics['peak_window_mae_kw']:.4f} kW")
    print(f"  P90 Quantile Coverage      : {metrics['p90_coverage']*100:.1f}%")
    print(f"  24-Hour Inference Latency  : {metrics['avg_24h_inference_latency_ms']:.4f} ms (Budget: < 10.0 ms)")
    print("✅ Residential Load Forecaster trained and saved.")
