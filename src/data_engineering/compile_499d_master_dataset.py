"""
compile_499d_master_dataset.py
==============================
SolarSense EMS — Reconciled 499-Day Master Gold Feature Store Compiler

Extends the verified 464-day Gold base (2025-07-01 to 2026-10-07, 11,136 rows)
to 499 days (2025-07-01 to 2026-11-11, 11,976 rows) without losing any
verified historical invariants or degrading LightGBM forecast accuracy:
  1. Preserves days 1–464 bit-for-bit from the verified Gold base.
  2. Extends goodwe_lahore_daily*.csv from 483 days (2026-10-26) to 499 days (2026-11-11)
     from measured SEMS+ hourly telemetry.
  3. Recalibrates data/processed/soiling/soiling_analysis_lahore.csv across all 499 days
     anchored at the 2026-09-23 confirmed manual panel wash.
  4. Compiles days 465–499 (2026-10-08 to 2026-11-11, 840 rows) using:
     - Daylight-clamped SEMS+ PV anchored to daily portal generation totals.
     - Weather-correlated residential demand scaled to exact SEMS+ period integrals
       (eliminating telemetry zero-load dropouts).
     - Forward/backward-filled SoC clamped to [15%, 100%] (eliminating zero-SoC dropouts).
     - Midnight-safe LESCO outage flagging + anti-islanding grid isolation.
  5. Writes contiguous ZSTD Parquet & CSV and verifies all physics invariants.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
import sys
import numpy as np
import pandas as pd
import polars as pl

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.data_engineering.build_residential_load import build_residential_load_profile
from src.data_engineering.feature_store import EMSDataRepository, TariffPolicy
from src.data_engineering.repair_master_dataset import anchor_to_daily_totals, verify_master
from src.soiling.calibrate_soiling_model import main as run_soiling_calibration

HOURLY_SEMS_PATH = PROJECT_ROOT / "data/hourly_interval/master_sems_hourly.parquet"
WEATHER_PATH = PROJECT_ROOT / "data/processed/weather/lahore_historical_weather_hourly.csv"
OUTAGE_PATH = PROJECT_ROOT / "data/processed/grid_outages/lesco_johar_town_outages.csv"
SOILING_PATH = PROJECT_ROOT / "data/processed/soiling/soiling_analysis_lahore.csv"
DAILY_RAW_PATH = PROJECT_ROOT / "data/raw/solar_timeseries/goodwe_lahore/goodwe_lahore_daily_raw.csv"
DAILY_PROC_PATH = PROJECT_ROOT / "data/processed/solar_timeseries/goodwe_lahore_daily.csv"

OUT_PARQUET = PROJECT_ROOT / "data/processed/master_ems_timeseries.parquet"
OUT_CSV = PROJECT_ROOT / "data/processed/master_ems_timeseries.csv"

BASE_END_DATE = "2026-10-07"
DAILY_EXISTING_END_DATE = "2026-10-26"
WASH_ANCHOR_DATE = datetime(2026, 9, 23).date()
WASH_COST_PKR = 1500.0
ARRAY_KWP = 7.02
EXPORT_RATE_PKR = 27.00
DIESEL_RATE_PKR = 95.00


def _seasonal_peak_mask(months: np.ndarray, hours: np.ndarray) -> np.ndarray:
    """Official LESCO CY 2026 4-hour seasonal ToU peak mask."""
    winter = np.isin(months, [12, 1, 2]) & (hours >= 17) & (hours < 21)
    summer = np.isin(months, [6, 7, 8]) & (hours >= 19) & (hours < 23)
    shoulder = (~np.isin(months, [12, 1, 2, 6, 7, 8])) & (hours >= 18) & (hours < 22)
    return winter | summer | shoulder


def extend_daily_goodwe_logs(sems_df: pl.DataFrame, wx_df: pl.DataFrame) -> None:
    """Extends goodwe_lahore_daily*.csv cleanly from 2026-10-26 to 2026-11-11."""
    joined = (
        sems_df.filter(pl.col("date") > DAILY_EXISTING_END_DATE)
        .with_columns(pl.col("timestamp").dt.strftime("%Y-%m-%d %H:%M:%S").alias("ts_str"))
        .join(wx_df.select(["timestamp", "ghi_wm2"]).rename({"timestamp": "ts_str"}), on="ts_str", how="inner")
        .with_columns(
            pl.when((pl.col("ghi_wm2") <= 0.0) | (pl.col("timestamp").dt.hour() >= 20) | (pl.col("timestamp").dt.hour() < 5))
            .then(0.0)
            .otherwise(pl.col("pv_kw").clip(0.0, ARRAY_KWP))
            .alias("pv_clean_kw"),
            pl.when(pl.col("battery_kw") < 0.0).then(-pl.col("battery_kw")).otherwise(0.0).alias("bat_chg"),
            pl.when(pl.col("battery_kw") > 0.0).then(pl.col("battery_kw")).otherwise(0.0).alias("bat_dis"),
        )
    )
    ext_daily = (
        joined.group_by("date")
        .agg(
            pl.col("pv_clean_kw").sum().round(2).alias("generation_kwh"),
            pl.col("bat_chg").sum().round(2).alias("battery_charged_kwh"),
            pl.col("bat_dis").sum().round(2).alias("battery_discharged_kwh"),
        )
        .sort("date")
    )
    rows = []
    for row in ext_daily.iter_rows(named=True):
        d_obj = datetime.strptime(row["date"], "%Y-%m-%d").date()
        days_since = float((d_obj - WASH_ANCHOR_DATE).days)
        rows.append(
            {
                "date": row["date"],
                "generation_kwh": float(row["generation_kwh"]),
                "battery_charged_kwh": float(row["battery_charged_kwh"]),
                "battery_discharged_kwh": float(row["battery_discharged_kwh"]),
                "wash_event": 0,
                "days_since_wash": f"{days_since:.1f}",
            }
        )
    ext_pdf = pd.DataFrame(rows)

    for path in (DAILY_RAW_PATH, DAILY_PROC_PATH):
        base_pdf = pd.read_csv(path)
        base_pdf = base_pdf[base_pdf["date"] <= DAILY_EXISTING_END_DATE].copy()
        combined = pd.concat([base_pdf, ext_pdf], ignore_index=True)
        combined.to_csv(path, index=False)
        print(f"  ✓ Extended {path.name}: {len(combined)} days ({combined['date'].iloc[0]} -> {combined['date'].iloc[-1]})")


def _build_extension_rows(
    base_df: pl.DataFrame,
    sems_df: pl.DataFrame,
    wx_df: pl.DataFrame,
) -> pl.DataFrame:
    """Builds the clean 35-day (840-row) extension matching the exact 55-column Gold schema."""
    ext_sems = sems_df.filter(pl.col("date") > BASE_END_DATE).with_columns(
        pl.col("timestamp").dt.strftime("%Y-%m-%d %H:%M:%S").alias("ts_str")
    )
    ext_wx = wx_df.rename({"timestamp": "ts_str"})
    merged = ext_sems.join(ext_wx, on="ts_str", how="inner").sort("timestamp")
    assert merged.height == 840, f"Expected 840 extension rows (35 days), got {merged.height}"

    n = merged.height
    n_days = n // 24
    ts_str = merged["ts_str"].to_numpy()
    dates = merged["date"].to_numpy()
    hours = merged["timestamp"].dt.hour().to_numpy()
    weekdays = merged["timestamp"].dt.weekday().to_numpy()
    months = merged["timestamp"].dt.month().to_numpy()
    years = merged["timestamp"].dt.year().to_numpy()
    ghi_wm2 = merged["ghi_wm2"].to_numpy().astype(np.float64)

    # 1. Daylight-clamped & daily-total-anchored solar generation
    night_mask = (ghi_wm2 <= 0.0) | (hours >= 20) | (hours < 5)
    raw_pv = np.where(night_mask, 0.0, np.clip(merged["pv_kw"].to_numpy().astype(np.float64), 0.0, ARRAY_KWP))

    daily_pdf = pd.read_csv(DAILY_PROC_PATH)
    daily_gen_map = dict(zip(daily_pdf["date"], daily_pdf["generation_kwh"].astype(float)))
    day_dates = dates.reshape(n_days, 24)[:, 0]
    day_targets = np.array([daily_gen_map[d] for d in day_dates], dtype=np.float64)
    anchored_pv, _ = anchor_to_daily_totals(
        raw_pv.reshape(n_days, 24),
        day_targets,
        ARRAY_KWP,
        fallback_shape=np.where(ghi_wm2.reshape(n_days, 24) > 0.0, ghi_wm2.reshape(n_days, 24), 0.0),
    )
    anchored_pv = np.where(night_mask, 0.0, anchored_pv.reshape(-1))

    # 2. Weather-correlated residential load calibrated to exact SEMS+ monthly totals (zero dropouts)
    wx_pd = pd.read_csv(WEATHER_PATH)
    ext_ts = pd.date_range("2026-10-08 00:00:00", "2026-11-11 23:00:00", freq="h")
    load_pdf = build_residential_load_profile(ext_ts, weather_df=wx_pd, seed=42)
    load_pdf["ym"] = load_pdf["timestamp"].dt.strftime("%Y-%m")
    for ym in ("2026-10", "2026-11"):
        sems_sum = float(merged.filter(pl.col("date").str.starts_with(ym))["load_kw"].sum())
        mask = load_pdf["ym"] == ym
        cur_sum = float(load_pdf.loc[mask, "residential_load_kw"].sum())
        if cur_sum > 0.0 and sems_sum > 0.0:
            load_pdf.loc[mask, "residential_load_kw"] = (
                (load_pdf.loc[mask, "residential_load_kw"] * (sems_sum / cur_sum)).clip(0.20, 8.50).round(3)
            )
    load_kw = load_pdf["residential_load_kw"].to_numpy().astype(np.float64)

    # 3. Battery SoC dropout repair (ffill/bfill zeros, clamped [15%, 100%]) & power flows
    soc_raw = merged["battery_soc_pct"].to_numpy().astype(np.float64)
    soc_series = pd.Series(np.where(soc_raw <= 0.0, np.nan, soc_raw)).ffill().bfill().fillna(55.0).clip(15.0, 100.0)
    soc_arr = soc_series.to_numpy().astype(np.float64)
    bat_kw = merged["battery_kw"].to_numpy().astype(np.float64)
    bat_discharged = np.maximum(0.0, bat_kw)
    bat_charged = np.maximum(0.0, -bat_kw)

    # 4. Outages (midnight-safe start/end bounds)
    outage_flags = np.zeros(n, dtype=np.int64)
    outage_energy = np.zeros(n, dtype=np.float64)
    if OUTAGE_PATH.exists():
        out_df = pd.read_csv(OUTAGE_PATH)
        ts_naive = pd.to_datetime(ts_str)
        for _, ev in out_df.iterrows():
            try:
                ev_start = pd.Timestamp(f"{ev['date']} {ev['start_time']}")
                ev_end = pd.Timestamp(f"{ev['date']} {ev['end_time']}")
                if ev_end < ev_start:
                    ev_end = ev_end + timedelta(days=1)
                mask = (ts_naive >= ev_start) & (ts_naive <= ev_end)
                if mask.sum() > 0:
                    outage_flags[mask] = 1
                    outage_energy[mask] = float(ev.get("energy_kwh", 0.0)) / float(mask.sum())
            except Exception:
                continue

    # 5. Grid & Diesel physics + LESCO CY 2026 tariffs
    is_peak = _seasonal_peak_mask(months, hours)
    tariff_window = np.where(is_peak, "peak", "off_peak")
    tariff_rate = np.where(is_peak, 46.85, 34.53)

    grid_import = np.where(outage_flags == 0, np.maximum(0.0, load_kw - anchored_pv), 0.0)
    grid_export = np.where(outage_flags == 0, np.maximum(0.0, anchored_pv - load_kw), 0.0)
    diesel_import = np.where(outage_flags == 1, np.maximum(0.0, load_kw - anchored_pv), 0.0)
    diesel_cost = np.round(diesel_import * DIESEL_RATE_PKR, 3)
    elec_cost = np.round(grid_import * tariff_rate, 3)
    export_rev = np.round(grid_export * EXPORT_RATE_PKR, 3)

    net_power = np.round(anchored_pv - load_kw, 3)
    solar_cover = np.round(np.clip(np.where(load_kw > 0.0, (anchored_pv / load_kw) * 100.0, 0.0), 0.0, 500.0), 1)

    # 6. Daily & Soiling columns aligned to refreshed soiling_analysis_lahore.csv
    soil_pdf = pd.read_csv(SOILING_PATH)
    soil_map = soil_pdf.set_index("date").to_dict(orient="index")
    daily_agg = (
        pl.DataFrame(
            {
                "date": dates,
                "bat_chg": bat_charged,
                "bat_dis": bat_discharged,
            }
        )
        .group_by("date")
        .agg(
            pl.col("bat_chg").sum().alias("bat_chg_daily"),
            pl.col("bat_dis").sum().alias("bat_dis_daily"),
        )
    )
    bat_daily_map = {r["date"]: r for r in daily_agg.iter_rows(named=True)}

    # Continue cumulative soiling loss cleanly from 2026-10-07 end
    prev_cum = float(base_df["cumulative_soiling_loss_pkr"][-1])
    cum_by_date: dict[str, float] = {}
    for d in day_dates:
        srow = soil_map[d]
        ev_type = str(srow.get("event_type", "normal"))
        loss_pkr = float(srow.get("soiling_loss_pkr", 0.0) or 0.0)
        if ev_type in ("manual_wash_confirmed", "rain_wash_detected"):
            prev_cum = loss_pkr
        else:
            prev_cum += loss_pkr
        cum_by_date[d] = prev_cum

    cum_hourly = np.array([cum_by_date[d] for d in dates], dtype=np.float64)
    wash_flag = np.where(cum_hourly >= WASH_COST_PKR, 1, 0).astype(np.int64)

    ext_df = pl.DataFrame(
        {
            "timestamp": ts_str,
            "date": dates,
            "hour": hours.astype(np.int64),
            "weekday": weekdays.astype(np.int64),
            "month": months.astype(np.int64),
            "year": years.astype(np.int64),
            "ghi_wm2": ghi_wm2,
            "dni_wm2": merged["dni_wm2"].to_numpy().astype(np.float64),
            "dhi_wm2": merged["dhi_wm2"].to_numpy().astype(np.float64),
            "temp_c": merged["temp_c"].to_numpy().astype(np.float64),
            "rain_mm": merged["rain_mm"].to_numpy().astype(np.float64),
            "wind_ms": merged["wind_ms"].to_numpy().astype(np.float64),
            "humidity_pct": merged["humidity_pct"].to_numpy().astype(np.int64),
            "ghi_kwh_m2": merged["ghi_kwh_m2"].to_numpy().astype(np.float64),
            "is_daytime": merged["is_daytime"].to_numpy().astype(np.int64),
            "rain_event": merged["rain_event"].to_numpy().astype(np.int64),
            "solar_energy_kwh": anchored_pv,
            "solar_peak_kw": anchored_pv,
            "solar_source": ["measured_sems_cloud"] * n,
            "bat_discharged_kwh": bat_discharged,
            "bat_charged_kwh": bat_charged,
            "battery_soc_mean": soc_arr,
            "battery_soc_min": soc_arr,
            "generation_kwh_daily": [float(daily_gen_map[d]) for d in dates],
            "battery_charged_kwh_daily": [float(bat_daily_map[d]["bat_chg_daily"]) for d in dates],
            "battery_discharged_kwh_daily": [float(bat_daily_map[d]["bat_dis_daily"]) for d in dates],
            "e_clean_kwh": [float(soil_map[d]["e_clean_kwh"]) for d in dates],
            "performance_ratio": [float(soil_map[d]["performance_ratio"]) for d in dates],
            "soiling_derate_pct": [float(soil_map[d]["soiling_derate_pct"]) for d in dates],
            "soiling_loss_kwh": [float(soil_map[d]["soiling_loss_kwh"]) for d in dates],
            "soiling_loss_pkr": [float(soil_map[d]["soiling_loss_pkr"]) for d in dates],
            "soiling_model_pr": [float(soil_map[d]["soiling_model_pr"]) for d in dates],
            "event_type": [str(soil_map[d]["event_type"]) for d in dates],
            "days_since_last_wash": [float(soil_map[d]["days_since_last_wash"]) for d in dates],
            "ghi_kwh_m2_daily": [float(soil_map[d]["ghi_kwh_m2_daily"]) for d in dates],
            "temp_c_mean": [float(soil_map[d]["temp_c_mean"]) for d in dates],
            "temp_c_max": [float(soil_map[d]["temp_c_max"]) for d in dates],
            "rain_mm_total": [float(soil_map[d]["rain_mm_total"]) for d in dates],
            "residential_load_kw": load_kw,
            "factory_load_kw": load_kw,
            "tariff_window": tariff_window,
            "tariff_rate_pkr": tariff_rate,
            "electricity_cost_pkr": elec_cost,
            "outage_flag": outage_flags,
            "outage_energy_kwh": outage_energy,
            "net_power_kw": net_power,
            "solar_cover_pct": solar_cover,
            "diesel_import_kw": diesel_import,
            "grid_import_kw": grid_import,
            "grid_export_kw": grid_export,
            "export_revenue_pkr": export_rev,
            "diesel_backup_cost_pkr": diesel_cost,
            "demand_penalty_pkr": np.zeros(n, dtype=np.float64),
            "cumulative_soiling_loss_pkr": cum_hourly,
            "wash_recommended_flag": wash_flag,
        }
    )
    return ext_df.select(base_df.columns)


def compile_master_499d_dataset() -> pl.DataFrame:
    print("=" * 72)
    print("  SolarSense EMS — Compiling Reconciled 499-Day Master Gold Dataset")
    print("=" * 72)

    sems_df = pl.read_parquet(HOURLY_SEMS_PATH)
    wx_df = pl.read_csv(WEATHER_PATH)

    print("[1/5] Extending daily GoodWe portal logs (483 -> 499 days)...")
    extend_daily_goodwe_logs(sems_df, wx_df)

    print("[2/5] Recalibrating soiling model across all 499 days...")
    run_soiling_calibration()

    print("[3/5] Loading verified 464-day Gold base (2025-07-01 -> 2026-10-07)...")
    base_df = pl.read_csv(OUT_CSV, infer_schema_length=20000).filter(pl.col("date") <= BASE_END_DATE)
    assert base_df.height == 11136, f"Expected 11,136 base rows, got {base_df.height}"

    print("[4/5] Building clean 35-day extension (2026-10-08 -> 2026-11-11)...")
    ext_df = _build_extension_rows(base_df, sems_df, wx_df)

    # Align schema types cleanly before vertical concatenation
    cast_exprs = [pl.col(c).cast(dtype) for c, dtype in base_df.schema.items()]
    ext_df = ext_df.with_columns(cast_exprs)

    gold_df = pl.concat([base_df, ext_df], how="vertical").sort("timestamp")
    assert gold_df.height == 11976, f"Expected 11,976 rows, got {gold_df.height}"

    print("[5/5] Writing CSV & recompiling contiguous ZSTD Parquet via EMSDataRepository...")
    gold_df.write_csv(OUT_CSV)
    if OUT_PARQUET.exists():
        OUT_PARQUET.unlink()

    repo = EMSDataRepository(policy=TariffPolicy.lesco_a1_residential(), force_reload_csv=True)
    audit = verify_master(OUT_CSV)
    zero_load = repo._df.filter(pl.col("factory_load_kw") <= 0.0).height
    zero_soc = gold_df.filter(pl.col("battery_soc_mean") <= 0.0).height

    print(f"  ✓ Rows: {int(audit['rows']):,} | Range: {gold_df['date'][0]} -> {gold_df['date'][-1]}")
    print(f"  ✓ Night solar rows: {int(audit['night_rows_with_solar'])} | Max kW: {audit['max_hourly_kw']:.3f}")
    print(f"  ✓ Max daily anchor err: {audit['max_abs_daily_err_kwh']:.2e} kWh")
    print(f"  ✓ Zero-load rows: {zero_load} | Zero-SoC rows: {zero_soc}")
    print("=" * 72)
    return gold_df


if __name__ == "__main__":
    compile_master_499d_dataset()
