#!/usr/bin/env python3
"""CLI runner for SolarSense EMS automated ML retraining, drift audit & soiling recalibration."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.forecast.retrain_pipeline import (
    DEFAULT_MODELS_DIR,
    DEFAULT_REPORTS_DIR,
    run_retrain_cycle,
)


def main() -> int:
    parser = argparse.ArgumentParser(description="Run SolarSense EMS shadow ML retrain cycle.")
    parser.add_argument("--dry-run", action="store_true", help="Evaluate candidates without promoting.")
    parser.add_argument(
        "--max-regression-pct",
        type=float,
        default=0.02,
        help="Max allowed relative regression before rollback (default: 0.02 = 2%%).",
    )
    parser.add_argument(
        "--purge-hours",
        type=int,
        default=24,
        help="Minimum chronological purge gap between splits (must be >= 24).",
    )
    parser.add_argument("--models-dir", type=Path, default=DEFAULT_MODELS_DIR)
    parser.add_argument("--reports-dir", type=Path, default=DEFAULT_REPORTS_DIR)
    parser.add_argument("--json", action="store_true", help="Print full JSON report to stdout.")
    args = parser.parse_args()

    report = run_retrain_cycle(
        models_dir=args.models_dir,
        reports_dir=args.reports_dir,
        purge_hours=args.purge_hours,
        max_regression_pct=args.max_regression_pct,
        dry_run=args.dry_run,
    )

    if args.json:
        print(json.dumps(report.to_dict(), indent=2, sort_keys=True))
        return 0

    print("=" * 72)
    print(f"SolarSense EMS — ML Retrain Cycle {report.run_id} ({report.overall_status})")
    print("=" * 72)
    for m in report.models:
        print(f"  [{m.task:6s}] {m.decision:18s} | warm 24h={m.warm_24h_latency_ms:.3f} ms | {m.reason}")
        if m.task in ("solar", "load"):
            cm = m.candidate_metrics
            print(
                f"           MAE={cm['mae_kw']:.4f} kW  RMSE={cm['rmse_kw']:.4f} kW  "
                f"PeakMAE={cm['peak_window_mae_kw']:.4f} kW  R2={cm['r2']:.4f}"
            )
        else:
            cm = m.candidate_metrics
            print(
                f"           PR-AUC={cm['pr_auc']:.4f}  ROC-AUC={cm['roc_auc']:.4f}  "
                f"Brier={cm['brier_score']:.4f}  thresh={cm['optimal_threshold']:.4f}"
            )
    print(f"  Combined warm 24h inference: {report.warm_combined_24h_latency_ms:.3f} ms (budget < 10.0 ms)")
    print(f"  Report written to: {report.report_path}")
    print("=" * 72)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
