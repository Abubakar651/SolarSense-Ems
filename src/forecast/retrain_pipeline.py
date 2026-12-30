"""
SolarSense EMS — Automated ML Retraining, Drift Monitoring & Soiling Recalibration
==================================================================================
Production MLOps pipeline for Station LHR-RES-01 (Lahore, Pakistan) enforcing:
1. Mandatory >= 24-hour purge gap across chronological train/val/test splits.
2. Strict cross-target feature isolation for solar, load, and outage models.
3. Shadow training into `.staging/`, fixed-split evaluation against incumbent models,
   physical invariant checks, warm < 10 ms latency gates, and atomic promotion/rollback.
4. Population Stability Index (PSI) drift monitoring on live telemetry distributions.
5. Incremental dust-soiling recalibration on clean/wash events via live_model.py.
6. Structured JSON evaluation reports persisted to data/processed/ml_reports/.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from datetime import date, datetime
import json
import logging
import os
from pathlib import Path
import shutil
import time
from typing import Any, Literal, Optional, Union

import numpy as np
import polars as pl
from sklearn.metrics import (
    average_precision_score,
    brier_score_loss,
    mean_absolute_error,
    r2_score,
    roc_auc_score,
    root_mean_squared_error,
)
from starlette.concurrency import run_in_threadpool

from src.api.recent_weather import RecentWeather
from src.api.telemetry_history import daily_energy
from src.data_engineering.feature_store import EMSDataRepository, PKT_TZ, TariffPolicy
from src.forecast.live_forecast import TelemetrySample
from src.forecast.train_residential_load import (
    LEGACY_MODEL_PATH as LEGACY_LOAD_MODEL_PATH,
    ResidentialLoadForecaster,
    train_residential_load_model,
)
from src.forecast.train_solar_pv import SolarPVForecaster, train_solar_pv_model
from src.grid_outage.predict_outage import OutageRiskPredictor, train_outage_classifier
from src.soiling.live_model import SoilingFit, fit_soiling, latest_clean_event

logger = logging.getLogger(__name__)

DEFAULT_MODELS_DIR = Path("models")
DEFAULT_REPORTS_DIR = Path("data/processed/ml_reports")
WARM_LATENCY_BUDGET_MS = 10.0

FORBIDDEN_FEATURES: dict[str, frozenset[str]] = {
    "solar": frozenset({
        "factory_load_kw",
        "factory_load_kw_lag_24h",
        "factory_load_kw_lag_48h",
        "factory_load_kw_lag_168h",
        "factory_load_kw_rolling_mean_7d_lag24",
        "outage_flag",
        "outage_flag_lag_24h",
        "outage_flag_lag_48h",
        "outage_flag_lag_168h",
        "outage_flag_rolling_mean_7d_lag24",
        "battery_soc_mean",
        "grid_import_kw",
        "diesel_import_kw",
    }),
    "load": frozenset({
        "effective_solar_kw",
        "effective_solar_kw_lag_24h",
        "effective_solar_kw_lag_48h",
        "effective_solar_kw_lag_168h",
        "effective_solar_kw_rolling_mean_7d_lag24",
        "solar_energy_kwh",
        "ghi_wm2",
        "dni_wm2",
        "dhi_wm2",
        "outage_flag",
        "outage_flag_lag_24h",
        "outage_flag_lag_48h",
        "outage_flag_lag_168h",
        "outage_flag_rolling_mean_7d_lag24",
        "battery_soc_mean",
    }),
    "outage": frozenset({
        "effective_solar_kw",
        "effective_solar_kw_lag_24h",
        "effective_solar_kw_lag_48h",
        "effective_solar_kw_lag_168h",
        "effective_solar_kw_rolling_mean_7d_lag24",
        "factory_load_kw",
        "factory_load_kw_lag_24h",
        "factory_load_kw_lag_48h",
        "factory_load_kw_lag_168h",
        "factory_load_kw_rolling_mean_7d_lag24",
        "battery_soc_mean",
    }),
}

ARTIFACT_FILES: dict[str, str] = {
    "solar": "solar_pv_lightgbm.joblib",
    "load": "residential_load_lightgbm.joblib",
    "outage": "outage_classifier.joblib",
}


# =====================================================================
# 1. Immutable DTOs
# =====================================================================


@dataclass(frozen=True, slots=True)
class ModelEvalResultDTO:
    task: str
    candidate_metrics: dict[str, float]
    incumbent_metrics: Optional[dict[str, float]]
    decision: Literal["promoted", "rolled_back", "bootstrap_promoted", "dry_run_pass", "dry_run_reject"]
    reason: str
    artifact_path: str
    archived_incumbent_path: Optional[str]
    warm_24h_latency_ms: float


@dataclass(frozen=True, slots=True)
class FeatureDriftDTO:
    feature: str
    psi: float
    train_mean: float
    live_mean: float
    status: Literal["healthy", "watch", "drift_detected"]


@dataclass(frozen=True, slots=True)
class DriftReportDTO:
    evaluated_at: str
    sample_hours: int
    status: Literal["healthy", "watch", "drift_detected"]
    features: tuple[FeatureDriftDTO, ...]
    outage_rate_train: float
    outage_rate_live: float
    retrain_recommended: bool


@dataclass(frozen=True, slots=True)
class SoilingRecalibrationDTO:
    evaluated_at: str
    status: Literal["calibrated", "collecting", "skipped"]
    clean_event: Optional[str]
    clean_date: Optional[str]
    clean_pr: Optional[float]
    loss_rate_per_day: Optional[float]
    fit_days: int
    as_of: Optional[str]


@dataclass(frozen=True, slots=True)
class RetrainCycleReportDTO:
    run_id: str
    started_at: str
    completed_at: str
    purge_hours: int
    max_regression_pct: float
    dry_run: bool
    models: tuple[ModelEvalResultDTO, ...]
    drift: Optional[DriftReportDTO]
    soiling: Optional[SoilingRecalibrationDTO]
    overall_status: Literal["promoted", "partial_rollback", "rolled_back", "dry_run"]
    warm_combined_24h_latency_ms: float
    report_path: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# =====================================================================
# 2. Leakage & Split Guardrails
# =====================================================================


def verify_cross_target_isolation(task: str, feature_names: Sequence[str]) -> None:
    """Raises ValueError if any forbidden cross-target column leaks into a task's feature set."""
    if task not in FORBIDDEN_FEATURES:
        raise ValueError(f"Unknown ML task '{task}'. Expected one of {sorted(FORBIDDEN_FEATURES)}")
    leaked = sorted(set(feature_names) & FORBIDDEN_FEATURES[task])
    if leaked:
        raise ValueError(f"Cross-target leakage detected for task '{task}': {leaked}")


def verify_purge_gap(
    train_df: pl.DataFrame,
    val_df: pl.DataFrame,
    test_df: pl.DataFrame,
    purge_hours: int,
) -> None:
    """Enforces minimum 24-hour chronological purge gaps between train/val and val/test splits."""
    if purge_hours < 24:
        raise ValueError(f"Mandatory purge gap must be >= 24 hours, got {purge_hours}")
    if train_df.is_empty() or val_df.is_empty() or test_df.is_empty():
        raise ValueError("Train, validation, and test splits must all be non-empty")

    train_max = train_df["timestamp"].max()
    val_min = val_df["timestamp"].min()
    val_max = val_df["timestamp"].max()
    test_min = test_df["timestamp"].min()

    gap_tv_h = (val_min - train_max).total_seconds() / 3600.0
    gap_vt_h = (test_min - val_max).total_seconds() / 3600.0
    if gap_tv_h < purge_hours:
        raise ValueError(f"Train/val purge gap violated: {gap_tv_h:.1f}h < {purge_hours}h")
    if gap_vt_h < purge_hours:
        raise ValueError(f"Val/test purge gap violated: {gap_vt_h:.1f}h < {purge_hours}h")


# =====================================================================
# 3. Drift Monitoring (PSI)
# =====================================================================


def compute_psi(reference: np.ndarray, current: np.ndarray, bins: int = 10) -> float:
    """Quantile-binned Population Stability Index (PSI) with epsilon smoothing."""
    ref = np.asarray(reference, dtype=np.float64)
    cur = np.asarray(current, dtype=np.float64)
    ref = ref[np.isfinite(ref)]
    cur = cur[np.isfinite(cur)]
    if ref.size < bins or cur.size == 0:
        return 0.0

    quantiles = np.linspace(0.0, 1.0, bins + 1)
    edges = np.unique(np.quantile(ref, quantiles))
    if edges.size < 2:
        return 0.0
    edges[0] = -np.inf
    edges[-1] = np.inf

    ref_counts, _ = np.histogram(ref, bins=edges)
    cur_counts, _ = np.histogram(cur, bins=edges)

    eps = 1e-6
    ref_pct = np.clip(ref_counts / max(ref.size, 1), eps, 1.0)
    cur_pct = np.clip(cur_counts / max(cur.size, 1), eps, 1.0)
    return float(np.sum((cur_pct - ref_pct) * np.log(cur_pct / ref_pct)))


def _psi_status(psi: float) -> Literal["healthy", "watch", "drift_detected"]:
    if psi >= 0.25:
        return "drift_detected"
    if psi >= 0.10:
        return "watch"
    return "healthy"


def evaluate_telemetry_drift(
    reference_solar_kw: np.ndarray,
    reference_load_kw: np.ndarray,
    reference_outage_flags: np.ndarray,
    live_solar_kw: np.ndarray,
    live_load_kw: np.ndarray,
    live_outage_flags: np.ndarray,
) -> DriftReportDTO:
    """Compares recent live telemetry distributions against training baseline using PSI."""
    ref_sol = np.asarray(reference_solar_kw, dtype=np.float64)
    live_sol = np.asarray(live_solar_kw, dtype=np.float64)
    ref_sol_day = ref_sol[ref_sol > 0.0]
    live_sol_day = live_sol[live_sol > 0.0]

    ref_load = np.asarray(reference_load_kw, dtype=np.float64)
    live_load = np.asarray(live_load_kw, dtype=np.float64)

    sol_psi = compute_psi(ref_sol_day, live_sol_day) if live_sol_day.size > 0 else 0.0
    load_psi = compute_psi(ref_load, live_load)

    sol_dto = FeatureDriftDTO(
        feature="effective_solar_kw_daylight",
        psi=round(sol_psi, 4),
        train_mean=round(float(np.mean(ref_sol_day)) if ref_sol_day.size else 0.0, 4),
        live_mean=round(float(np.mean(live_sol_day)) if live_sol_day.size else 0.0, 4),
        status=_psi_status(sol_psi),
    )
    load_dto = FeatureDriftDTO(
        feature="factory_load_kw",
        psi=round(load_psi, 4),
        train_mean=round(float(np.mean(ref_load)) if ref_load.size else 0.0, 4),
        live_mean=round(float(np.mean(live_load)) if live_load.size else 0.0, 4),
        status=_psi_status(load_psi),
    )

    out_train = float(np.mean(reference_outage_flags)) if len(reference_outage_flags) else 0.0
    out_live = float(np.mean(live_outage_flags)) if len(live_outage_flags) else 0.0
    out_shift = abs(out_live - out_train)

    features = (sol_dto, load_dto)
    if any(f.status == "drift_detected" for f in features) or out_shift >= 0.03:
        overall: Literal["healthy", "watch", "drift_detected"] = "drift_detected"
        recommended = True
    elif any(f.status == "watch" for f in features) or out_shift >= 0.015:
        overall = "watch"
        recommended = False
    else:
        overall = "healthy"
        recommended = False

    return DriftReportDTO(
        evaluated_at=datetime.now(PKT_TZ).isoformat(),
        sample_hours=int(len(live_load)),
        status=overall,
        features=features,
        outage_rate_train=round(out_train, 5),
        outage_rate_live=round(out_live, 5),
        retrain_recommended=recommended,
    )


# =====================================================================
# 4. Incremental Soiling Recalibration
# =====================================================================


def recalibrate_soiling(
    live_samples: Sequence[TelemetrySample],
    washes: Sequence[date],
    weather: RecentWeather,
    today: date,
    pv_kwp: float = 7.02,
) -> SoilingRecalibrationDTO:
    """Incrementally recalibrates the exponential dust-soiling model after the latest clean event."""
    now_iso = datetime.now(PKT_TZ).isoformat()
    clean = latest_clean_event(washes, weather.days, weather.rain_mm, today)
    if clean is None:
        return SoilingRecalibrationDTO(
            evaluated_at=now_iso,
            status="collecting",
            clean_event=None,
            clean_date=None,
            clean_pr=None,
            loss_rate_per_day=None,
            fit_days=0,
            as_of=None,
        )

    daily = daily_energy(live_samples, before=today)
    days = [date.fromisoformat(d.date) for d in daily]
    ghi = [weather.ghi_on(d) for d in days]
    fit = fit_soiling(
        clean,
        days,
        [d.solar_kwh for d in daily],
        [np.nan if g is None else g for g in ghi],
        pv_kwp,
    )
    if isinstance(fit, SoilingFit):
        return SoilingRecalibrationDTO(
            evaluated_at=now_iso,
            status="calibrated",
            clean_event=fit.clean.kind,
            clean_date=fit.clean.day.isoformat(),
            clean_pr=round(fit.clean_pr, 5),
            loss_rate_per_day=round(fit.loss_rate_per_day, 6),
            fit_days=fit.fit_days,
            as_of=fit.as_of.isoformat(),
        )
    return SoilingRecalibrationDTO(
        evaluated_at=now_iso,
        status="collecting",
        clean_event=clean.kind,
        clean_date=clean.day.isoformat(),
        clean_pr=None,
        loss_rate_per_day=None,
        fit_days=fit.fit_days,
        as_of=None,
    )


# =====================================================================
# 5. Fixed-Split Model Evaluation & Regression Gates
# =====================================================================


def _benchmark_24h(fn: Callable[[], Any], warmup: int = 5, runs: int = 50) -> float:
    for _ in range(warmup):
        fn()
    latencies = []
    for _ in range(runs):
        t0 = time.perf_counter()
        fn()
        latencies.append((time.perf_counter() - t0) * 1000.0)
    latencies.sort()
    return float(latencies[len(latencies) // 2])


def _peak_mask(X: np.ndarray, feature_names: Sequence[str], policy: TariffPolicy) -> np.ndarray:
    h_idx = feature_names.index("hour")
    m_idx = feature_names.index("month")
    hours = X[:, h_idx].astype(np.int64)
    months = X[:, m_idx].astype(np.int64)
    mask = np.zeros(X.shape[0], dtype=bool)
    for m in np.unique(months):
        mask |= (months == m) & np.isin(hours, policy.get_peak_hours_for_month(int(m)))
    return mask


def _eval_solar(
    model: SolarPVForecaster,
    X_test: np.ndarray,
    y_test: np.ndarray,
    policy: TariffPolicy,
) -> dict[str, float]:
    fn = list(model.feature_names)
    ghi_idx = fn.index("ghi_wm2")
    lag_idx = fn.index("lag_24h")
    preds = np.concatenate([
        model.predict_24h(X_test[i : i + 24])
        for i in range(0, len(X_test), 24)
    ])[: len(y_test)]

    peak_m = _peak_mask(X_test, fn, policy)
    night_violations = int(np.sum((X_test[:, ghi_idx] <= 0.0) & (preds > 0.0)))
    X_24 = np.ascontiguousarray(X_test[:24], dtype=np.float64)
    warm_ms = _benchmark_24h(lambda: model.predict_24h(X_24))

    return {
        "r2": round(float(r2_score(y_test, preds)), 4),
        "mae_kw": round(float(mean_absolute_error(y_test, preds)), 4),
        "rmse_kw": round(float(root_mean_squared_error(y_test, preds)), 4),
        "peak_window_mae_kw": round(float(mean_absolute_error(y_test[peak_m], preds[peak_m])) if np.any(peak_m) else 0.0, 4),
        "baseline_mae_kw": round(float(mean_absolute_error(y_test, X_test[:, lag_idx])), 4),
        "night_solar_violations": float(night_violations),
        "warm_24h_latency_ms": round(warm_ms, 4),
    }


def _eval_load(
    model: ResidentialLoadForecaster,
    X_test: np.ndarray,
    y_test: np.ndarray,
    policy: TariffPolicy,
) -> dict[str, float]:
    fn = list(model.feature_names)
    y_pred, y_p90 = model.predict_24h(X_test)
    peak_m = _peak_mask(X_test, fn, policy)
    non_crossing_violations = int(np.sum((y_p90 < y_pred) | (y_pred < 0.0)))
    X_24 = np.ascontiguousarray(X_test[:24], dtype=np.float64)
    warm_ms = _benchmark_24h(lambda: model.predict_24h(X_24))

    return {
        "r2": round(float(r2_score(y_test, y_pred)), 4),
        "mae_kw": round(float(mean_absolute_error(y_test, y_pred)), 4),
        "rmse_kw": round(float(root_mean_squared_error(y_test, y_pred)), 4),
        "peak_window_mae_kw": round(float(mean_absolute_error(y_test[peak_m], y_pred[peak_m])) if np.any(peak_m) else 0.0, 4),
        "p90_coverage": round(float(np.mean(y_test <= y_p90)), 4),
        "non_crossing_violations": float(non_crossing_violations),
        "warm_24h_latency_ms": round(warm_ms, 4),
    }


def _eval_outage(
    model: OutageRiskPredictor,
    X_test: np.ndarray,
    y_test: np.ndarray,
) -> dict[str, float]:
    probs = model.predict_proba_24h(X_test)
    bound_violations = int(np.sum((probs < 0.0) | (probs > 1.0) | ~np.isfinite(probs)))
    X_24 = np.ascontiguousarray(X_test[:24], dtype=np.float64)
    warm_ms = _benchmark_24h(lambda: model.predict_proba_24h(X_24))

    return {
        "pr_auc": round(float(average_precision_score(y_test, probs)), 4),
        "roc_auc": round(float(roc_auc_score(y_test, probs)), 4),
        "brier_score": round(float(brier_score_loss(y_test, probs)), 4),
        "optimal_threshold": round(float(model.optimal_threshold), 4),
        "prob_bound_violations": float(bound_violations),
        "warm_24h_latency_ms": round(warm_ms, 4),
    }


def check_promotion_gate(
    task: str,
    candidate: dict[str, float],
    incumbent: Optional[dict[str, float]],
    max_regression_pct: float = 0.02,
    latency_budget_ms: float = WARM_LATENCY_BUDGET_MS,
) -> tuple[bool, str]:
    """Determines whether a candidate model passes physics, latency, and non-regression gates."""
    if candidate.get("warm_24h_latency_ms", 0.0) >= latency_budget_ms:
        return (
            False,
            f"warm 24h latency {candidate['warm_24h_latency_ms']:.2f} ms >= {latency_budget_ms:.1f} ms budget",
        )
    if task == "solar" and candidate.get("night_solar_violations", 0.0) > 0:
        return False, "physical violation: night solar > 0 kW"
    if task == "load" and candidate.get("non_crossing_violations", 0.0) > 0:
        return False, "physical violation: p90 < point or negative load"
    if task == "outage" and candidate.get("prob_bound_violations", 0.0) > 0:
        return False, "physical violation: outage probability outside [0, 1]"

    if incumbent is None:
        return True, "no incumbent artifact; bootstrap promotion passed physics & latency gates"

    tol = max(0.0, float(max_regression_pct))
    if task == "solar":
        if candidate["mae_kw"] > incumbent["mae_kw"] * (1.0 + tol):
            return False, f"solar MAE regressed ({candidate['mae_kw']:.4f} > {incumbent['mae_kw']:.4f} + {tol*100:.1f}%)"
        if candidate["peak_window_mae_kw"] > incumbent["peak_window_mae_kw"] * (1.0 + tol) + 0.01:
            return False, (
                f"solar peak-window MAE regressed ({candidate['peak_window_mae_kw']:.4f} vs {incumbent['peak_window_mae_kw']:.4f})"
            )
        return True, f"passed (MAE {incumbent['mae_kw']:.4f} -> {candidate['mae_kw']:.4f} kW)"

    if task == "load":
        if candidate["mae_kw"] > incumbent["mae_kw"] * (1.0 + tol):
            return False, f"load MAE regressed ({candidate['mae_kw']:.4f} > {incumbent['mae_kw']:.4f} + {tol*100:.1f}%)"
        if candidate["peak_window_mae_kw"] > incumbent["peak_window_mae_kw"] * (1.0 + tol) + 0.02:
            return False, (
                f"load peak-window MAE regressed ({candidate['peak_window_mae_kw']:.4f} vs {incumbent['peak_window_mae_kw']:.4f})"
            )
        return True, f"passed (MAE {incumbent['mae_kw']:.4f} -> {candidate['mae_kw']:.4f} kW)"

    # outage
    if candidate["brier_score"] > incumbent["brier_score"] * (1.0 + tol) + 0.002:
        return False, (
            f"outage Brier regressed ({candidate['brier_score']:.4f} vs {incumbent['brier_score']:.4f})"
        )
    if candidate["pr_auc"] < incumbent["pr_auc"] * (1.0 - tol) - 0.005:
        return False, (
            f"outage PR-AUC regressed ({candidate['pr_auc']:.4f} vs {incumbent['pr_auc']:.4f})"
        )
    return True, (
        f"passed (PR-AUC {incumbent['pr_auc']:.4f} -> {candidate['pr_auc']:.4f}, "
        f"Brier {incumbent['brier_score']:.4f} -> {candidate['brier_score']:.4f})"
    )


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def _promote_or_rollback(
    task: str,
    staging_path: Path,
    active_path: Path,
    archive_dir: Path,
    passed: bool,
    incumbent_exists: bool,
    dry_run: bool,
    reason: str,
    candidate_metrics: dict[str, float],
    incumbent_metrics: Optional[dict[str, float]],
    mirror_legacy_load: bool,
) -> ModelEvalResultDTO:
    archived_path: Optional[str] = None
    if dry_run:
        if staging_path.exists():
            staging_path.unlink()
        decision: Literal["promoted", "rolled_back", "bootstrap_promoted", "dry_run_pass", "dry_run_reject"] = (
            "dry_run_pass" if passed else "dry_run_reject"
        )
    elif passed:
        if incumbent_exists and active_path.exists():
            archive_dir.mkdir(parents=True, exist_ok=True)
            dst = archive_dir / active_path.name
            shutil.copy2(active_path, dst)
            archived_path = str(dst)
        active_path.parent.mkdir(parents=True, exist_ok=True)
        os.replace(staging_path, active_path)
        if task == "load" and mirror_legacy_load:
            shutil.copy2(active_path, LEGACY_LOAD_MODEL_PATH)
        decision = "promoted" if incumbent_exists else "bootstrap_promoted"
    else:
        if staging_path.exists():
            staging_path.unlink()
        decision = "rolled_back"

    return ModelEvalResultDTO(
        task=task,
        candidate_metrics=candidate_metrics,
        incumbent_metrics=incumbent_metrics,
        decision=decision,
        reason=reason,
        artifact_path=str(active_path),
        archived_incumbent_path=archived_path,
        warm_24h_latency_ms=candidate_metrics["warm_24h_latency_ms"],
    )


# =====================================================================
# 6. Full Automated Retraining Cycle
# =====================================================================


def run_retrain_cycle(
    repo: Optional[EMSDataRepository] = None,
    models_dir: Union[str, Path] = DEFAULT_MODELS_DIR,
    reports_dir: Union[str, Path] = DEFAULT_REPORTS_DIR,
    purge_hours: int = 24,
    max_regression_pct: float = 0.02,
    dry_run: bool = False,
    live_samples: Optional[Sequence[TelemetrySample]] = None,
    washes: Optional[Sequence[date]] = None,
    weather: Optional[RecentWeather] = None,
    pv_kwp: float = 7.02,
) -> RetrainCycleReportDTO:
    """
    Runs a complete shadow retraining, fixed-split evaluation, drift audit,
    incremental soiling recalibration, and atomic promotion/rollback cycle.
    """
    if purge_hours < 24:
        raise ValueError(f"purge_hours must be >= 24, got {purge_hours}")

    started_dt = datetime.now(PKT_TZ)
    run_id = started_dt.strftime("%Y%m%dT%H%M%S")
    active_repo = repo or EMSDataRepository(policy=TariffPolicy.lesco_a1_residential())
    policy = TariffPolicy.lesco_a1_residential()
    models_path = Path(models_dir)
    staging_dir = models_path / ".staging"
    staging_dir.mkdir(parents=True, exist_ok=True)
    archive_dir = models_path / "archive" / run_id
    reports_path = Path(reports_dir)
    mirror_legacy = models_path.resolve() == DEFAULT_MODELS_DIR.resolve()

    # Enforce mandatory 24h purge gap & cross-target isolation before fitting anything
    raw_train, raw_val, raw_test = active_repo.get_raw_splits(purge_hours=purge_hours)
    verify_purge_gap(raw_train, raw_val, raw_test, purge_hours=purge_hours)

    splits_map = {
        task: active_repo.get_ml_feature_matrix(task=task, purge_hours=purge_hours)
        for task in ("solar", "load", "outage")
    }
    for task, sp in splits_map.items():
        verify_cross_target_isolation(task, sp.feature_names)

    results: list[ModelEvalResultDTO] = []

    try:
        # ---- Solar PV Forecaster ----
        sp_sol = splits_map["solar"]
        X_sol_test = np.ascontiguousarray(sp_sol.test_features.to_numpy(), dtype=np.float64)
        y_sol_test = np.asarray(sp_sol.test_target, dtype=np.float64)
        sol_active = models_path / ARTIFACT_FILES["solar"]
        sol_stage = staging_dir / ARTIFACT_FILES["solar"]
        sol_inc = _eval_solar(SolarPVForecaster.load(sol_active), X_sol_test, y_sol_test, policy) if sol_active.exists() else None
        cand_sol, _ = train_solar_pv_model(repo=active_repo, save_path=sol_stage)
        sol_metrics = _eval_solar(cand_sol, X_sol_test, y_sol_test, policy)
        sol_pass, sol_reason = check_promotion_gate("solar", sol_metrics, sol_inc, max_regression_pct)
        results.append(
            _promote_or_rollback(
                "solar", sol_stage, sol_active, archive_dir, sol_pass,
                sol_active.exists(), dry_run, sol_reason, sol_metrics, sol_inc, mirror_legacy,
            )
        )

        # ---- Residential Load Forecaster ----
        sp_load = splits_map["load"]
        X_load_test = np.ascontiguousarray(sp_load.test_features.to_numpy(), dtype=np.float64)
        y_load_test = np.asarray(sp_load.test_target, dtype=np.float64)
        load_active = models_path / ARTIFACT_FILES["load"]
        load_stage = staging_dir / ARTIFACT_FILES["load"]
        load_inc = _eval_load(ResidentialLoadForecaster.load(load_active), X_load_test, y_load_test, policy) if load_active.exists() else None
        cand_load, _ = train_residential_load_model(repo=active_repo, save_path=load_stage)
        load_metrics = _eval_load(cand_load, X_load_test, y_load_test, policy)
        load_pass, load_reason = check_promotion_gate("load", load_metrics, load_inc, max_regression_pct)
        results.append(
            _promote_or_rollback(
                "load", load_stage, load_active, archive_dir, load_pass,
                load_active.exists(), dry_run, load_reason, load_metrics, load_inc, mirror_legacy,
            )
        )

        # ---- Outage Risk Classifier ----
        sp_out = splits_map["outage"]
        X_out_test = np.ascontiguousarray(sp_out.test_features.to_numpy(), dtype=np.float64)
        y_out_test = np.asarray(sp_out.test_target, dtype=np.int8)
        out_active = models_path / ARTIFACT_FILES["outage"]
        out_stage = staging_dir / ARTIFACT_FILES["outage"]
        out_inc = _eval_outage(OutageRiskPredictor.load(out_active), X_out_test, y_out_test) if out_active.exists() else None
        cand_out, _ = train_outage_classifier(repo=active_repo, save_path=out_stage)
        out_metrics = _eval_outage(cand_out, X_out_test, y_out_test)
        out_pass, out_reason = check_promotion_gate("outage", out_metrics, out_inc, max_regression_pct)
        results.append(
            _promote_or_rollback(
                "outage", out_stage, out_active, archive_dir, out_pass,
                out_active.exists(), dry_run, out_reason, out_metrics, out_inc, mirror_legacy,
            )
        )
    finally:
        if staging_dir.exists():
            shutil.rmtree(staging_dir, ignore_errors=True)

    # ---- Drift Monitoring ----
    drift_report: Optional[DriftReportDTO] = None
    if live_samples:
        live_solar = np.array([s.pv_power_w / 1000.0 for s in live_samples], dtype=np.float64)
        live_load = np.array([s.load_power_w / 1000.0 for s in live_samples], dtype=np.float64)
        live_outage = np.array([1.0 if s.is_blackout else 0.0 for s in live_samples], dtype=np.float64)
        drift_report = evaluate_telemetry_drift(
            reference_solar_kw=raw_train["effective_solar_kw"].to_numpy(),
            reference_load_kw=raw_train["factory_load_kw"].to_numpy(),
            reference_outage_flags=raw_train["outage_flag"].to_numpy(),
            live_solar_kw=live_solar,
            live_load_kw=live_load,
            live_outage_flags=live_outage,
        )

    # ---- Incremental Soiling Recalibration ----
    soiling_report: Optional[SoilingRecalibrationDTO] = None
    if live_samples is not None and washes is not None and weather is not None:
        soiling_report = recalibrate_soiling(
            live_samples=live_samples,
            washes=washes,
            weather=weather,
            today=started_dt.date(),
            pv_kwp=pv_kwp,
        )

    combined_ms = round(sum(r.warm_24h_latency_ms for r in results), 4)
    if dry_run:
        overall: Literal["promoted", "partial_rollback", "rolled_back", "dry_run"] = "dry_run"
    else:
        promoted_cnt = sum(1 for r in results if r.decision in ("promoted", "bootstrap_promoted"))
        if promoted_cnt == len(results):
            overall = "promoted"
        elif promoted_cnt == 0:
            overall = "rolled_back"
        else:
            overall = "partial_rollback"

    report_file = reports_path / f"retrain_{run_id}.json"
    completed_dt = datetime.now(PKT_TZ)
    report = RetrainCycleReportDTO(
        run_id=run_id,
        started_at=started_dt.isoformat(),
        completed_at=completed_dt.isoformat(),
        purge_hours=purge_hours,
        max_regression_pct=max_regression_pct,
        dry_run=dry_run,
        models=tuple(results),
        drift=drift_report,
        soiling=soiling_report,
        overall_status=overall,
        warm_combined_24h_latency_ms=combined_ms,
        report_path=str(report_file),
    )
    payload = report.to_dict()
    _atomic_write_json(report_file, payload)
    _atomic_write_json(reports_path / "latest_retrain_report.json", payload)
    return report


def load_latest_retrain_report(reports_dir: Union[str, Path] = DEFAULT_REPORTS_DIR) -> Optional[dict[str, Any]]:
    """Loads the most recent persisted retrain evaluation report, if any."""
    path = Path(reports_dir) / "latest_retrain_report.json"
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


async def run_ml_retrain_scheduler(
    repo: EMSDataRepository,
    interval_hours: int,
    on_promoted: Optional[Callable[[], None]] = None,
    models_dir: Union[str, Path] = DEFAULT_MODELS_DIR,
    reports_dir: Union[str, Path] = DEFAULT_REPORTS_DIR,
) -> None:
    """Periodic background scheduler running shadow retrains & atomically reloading promoted models."""
    if interval_hours <= 0:
        return
    interval_s = interval_hours * 3600
    while True:
        await asyncio.sleep(interval_s)
        try:
            report = await run_in_threadpool(
                run_retrain_cycle,
                repo=repo,
                models_dir=models_dir,
                reports_dir=reports_dir,
            )
            if report.overall_status in ("promoted", "partial_rollback"):
                repo.reload_forecasters()
                if on_promoted is not None:
                    on_promoted()
            logger.info(
                "ML retrain cycle %s finished: status=%s combined_24h_ms=%.2f",
                report.run_id,
                report.overall_status,
                report.warm_combined_24h_latency_ms,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Scheduled ML retrain cycle failed; keeping incumbent models active.")
