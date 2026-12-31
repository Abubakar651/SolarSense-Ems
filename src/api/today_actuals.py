"""
Live today's hourly actuals (SS-22) and exact Decimal ToU savings so far (SS-20).

Merges GoodWe SEMS+ `statisticsAndPreV2` intraday curve (continuous from 00:00 PKT)
with logged `inverter_samples` (overriding exact matching minutes when both exist).
Uses Polars/NumPy for minute-to-hour aggregation and `decimal.Decimal` (`ROUND_HALF_EVEN`)
for cumulative PKR billing math.

Physical invariants enforced on every point:
- Zero Nocturnal Solar Leakage: PV output is strictly 0.0 kW during 20:00–04:59 PKT.
- Anti-Islanding Blackout Isolation: Grid import and export are strictly 0.0 kW during outages.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from decimal import ROUND_HALF_EVEN, Decimal
import math
from typing import Any, Literal

import polars as pl
from pydantic import BaseModel

from src.api.site_tariff import MarginalRates, marginal_rates
from src.api.user_site import UserSite
from src.data_engineering.feature_store import PKT_TZ
from src.forecast.live_forecast import TelemetrySample
from src.optimizer.lesco_2026_tariff_and_dispatch import LescoCY2026TariffEngine

TodaySavingsSource = Literal["live_samples", "sems_curve", "hybrid", "unavailable"]

_PKR_Q = Decimal("0.01")
_KWH_Q = Decimal("0.001")
_ZERO = Decimal("0")


def _fmt_pkr(value: Decimal) -> str:
    return f"{value.quantize(_PKR_Q, rounding=ROUND_HALF_EVEN):.2f}"


def _fmt_kwh(value: Decimal) -> str:
    return f"{value.quantize(_KWH_Q, rounding=ROUND_HALF_EVEN):.3f}"


def _to_dec_kwh(value: float) -> Decimal:
    return Decimal(str(round(max(0.0, value), 6)))


def _is_night_hour(hour: int) -> bool:
    return hour >= 20 or hour < 5


def _parse_curve_tp_pkt(tp: Any) -> datetime | None:
    if not isinstance(tp, str) or not tp.strip():
        return None
    text = tp.strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=PKT_TZ)
        except ValueError:
            continue
    return None


class TodayHourlyActualsOut(BaseModel):
    solar_kw: list[float | None]
    load_kw: list[float | None]
    soc_pct: list[float | None]
    grid_import_kw: list[float | None]
    grid_export_kw: list[float | None]


class TodayIntradayPointOut(BaseModel):
    time: str  # local HH:MM
    minute_of_day: int
    solar_kw: float
    load_kw: float
    grid_import_kw: float
    soc_pct: float | None


class TodaySavingsOut(BaseModel):
    date: str
    as_of: str
    source: TodaySavingsSource
    is_live: bool
    saved_so_far_pkr: str
    peak_avoided_kwh: str
    peak_rate_pkr: str
    peak_savings_pkr: str
    off_peak_avoided_kwh: str
    off_peak_rate_pkr: str
    off_peak_savings_pkr: str
    export_kwh: str
    export_rate_pkr: str
    export_savings_pkr: str
    self_used_kwh: str
    solar_kwh: str
    load_kwh: str
    import_kwh: str
    peak_start_hour: int
    peak_end_hour: int
    peak_solar_kw: float | None = None
    peak_solar_at: str | None = None
    hourly_actuals: TodayHourlyActualsOut
    intraday_actuals: list[TodayIntradayPointOut] = []


_RECORD_SCHEMA: dict[str, Any] = {
    "minute_of_day": pl.Int32,
    "hour": pl.Int32,
    "pv_kw": pl.Float64,
    "load_kw": pl.Float64,
    "import_kw": pl.Float64,
    "export_kw": pl.Float64,
    "soc_pct": pl.Float64,
    "priority": pl.Int8,
}


def _sample_records(
    samples: Sequence[TelemetrySample],
    now_pkt: datetime,
) -> list[dict[str, Any]]:
    """Extracts minute-indexed records from local `inverter_samples` for today up to `now_pkt`."""
    today = now_pkt.date()
    now_utc = now_pkt.astimezone(timezone.utc)
    by_minute: dict[int, dict[str, Any]] = {}

    for s in samples:
        ts_utc = s.recorded_at.astimezone(timezone.utc)
        if ts_utc > now_utc:
            continue
        ts_pkt = ts_utc.astimezone(PKT_TZ)
        if ts_pkt.date() != today:
            continue
        hour = ts_pkt.hour
        mod = hour * 60 + ts_pkt.minute
        pv_kw = 0.0 if _is_night_hour(hour) else max(0.0, float(s.pv_power_w) / 1000.0)
        load_kw = max(0.0, float(s.load_power_w) / 1000.0)
        if s.is_blackout:
            imp_kw = 0.0
            exp_kw = 0.0
        else:
            imp_kw = max(0.0, -float(s.grid_power_w) / 1000.0)
            exp_kw = max(0.0, float(s.grid_power_w) / 1000.0)
        soc_pct = max(0.0, min(100.0, float(s.battery_soc_pct)))
        # Last sample in a given minute wins (priority=2 overrides SEMS+ curve priority=1).
        by_minute[mod] = {
            "minute_of_day": mod,
            "hour": hour,
            "pv_kw": pv_kw,
            "load_kw": load_kw,
            "import_kw": imp_kw,
            "export_kw": exp_kw,
            "soc_pct": soc_pct,
            "priority": 2,
        }
    return list(by_minute.values())


def _sems_curve_records(
    curve_data: Mapping[str, Any] | None,
    now_pkt: datetime,
) -> list[dict[str, Any]]:
    """
    Extracts minute-indexed records from a SEMS+ `statisticsAndPreV2` curve for today up to `now_pkt`.
    Sign convention: `pGrid > 0` is export, `pGrid < 0` is import.
    """
    if not curve_data or not curve_data.get("dataList"):
        return []

    today = now_pkt.date()
    today_iso = today.isoformat()
    now_hms = (now_pkt.hour, now_pkt.minute, now_pkt.second)
    per_min: dict[int, dict[str, float]] = {}
    hour_of_min: dict[int, int] = {}

    for entry in curve_data.get("dataList") or []:
        if not isinstance(entry, dict):
            continue
        item = entry.get("item")
        if item not in ("pSystem", "pConsum", "pGrid", "soc", "gridConnStu"):
            continue
        for pt in entry.get("powerData") or []:
            if not isinstance(pt, dict) or pt.get("power") is None:
                continue
            tp = pt.get("tp")
            if isinstance(tp, str) and len(tp) == 19 and tp[10] in (" ", "T") and tp[13] == ":" and tp[16] == ":":
                if tp[:10] != today_iso:
                    continue
                try:
                    hour = int(tp[11:13])
                    minute = int(tp[14:16])
                    sec = int(tp[17:19])
                except ValueError:
                    continue
                if hour > 23 or minute > 59 or sec > 59 or (hour, minute, sec) > now_hms:
                    continue
            else:
                dt_pkt = _parse_curve_tp_pkt(tp)
                if dt_pkt is None or dt_pkt.date() != today or dt_pkt > now_pkt:
                    continue
                hour = dt_pkt.hour
                minute = dt_pkt.minute
            try:
                val = float(pt["power"])
            except (TypeError, ValueError):
                continue
            mod = hour * 60 + minute
            hour_of_min[mod] = hour
            per_min.setdefault(mod, {})[str(item)] = val

    records: list[dict[str, Any]] = []
    for mod, vals in per_min.items():
        if "pSystem" not in vals and "pConsum" not in vals and "pGrid" not in vals:
            continue
        hour = hour_of_min[mod]
        pv_kw = 0.0 if _is_night_hour(hour) else max(0.0, vals.get("pSystem", 0.0))
        load_kw = max(0.0, vals.get("pConsum", 0.0))
        is_blackout = vals.get("gridConnStu") == 0.0
        if is_blackout:
            imp_kw = 0.0
            exp_kw = 0.0
        else:
            p_grid = vals.get("pGrid", 0.0)
            imp_kw = max(0.0, -p_grid)
            exp_kw = max(0.0, p_grid)
        soc_raw = vals.get("soc")
        soc_pct = max(0.0, min(100.0, soc_raw)) if soc_raw is not None else float("nan")
        records.append(
            {
                "minute_of_day": mod,
                "hour": hour,
                "pv_kw": pv_kw,
                "load_kw": load_kw,
                "import_kw": imp_kw,
                "export_kw": exp_kw,
                "soc_pct": soc_pct,
                "priority": 1,
            }
        )
    return records


def _empty_output(
    now_pkt: datetime,
    peak_start: int,
    peak_end: int,
    rates: MarginalRates,
) -> TodaySavingsOut:
    nones: list[float | None] = [None] * 24
    return TodaySavingsOut(
        date=now_pkt.date().isoformat(),
        as_of=now_pkt.strftime("%H:%M"),
        source="unavailable",
        is_live=False,
        saved_so_far_pkr="0.00",
        peak_avoided_kwh="0.000",
        peak_rate_pkr=_fmt_pkr(rates.peak_pkr_per_kwh),
        peak_savings_pkr="0.00",
        off_peak_avoided_kwh="0.000",
        off_peak_rate_pkr=_fmt_pkr(rates.off_peak_pkr_per_kwh),
        off_peak_savings_pkr="0.00",
        export_kwh="0.000",
        export_rate_pkr=_fmt_pkr(rates.export_pkr_per_kwh),
        export_savings_pkr="0.00",
        self_used_kwh="0.000",
        solar_kwh="0.000",
        load_kwh="0.000",
        import_kwh="0.000",
        peak_start_hour=peak_start,
        peak_end_hour=peak_end,
        peak_solar_kw=None,
        peak_solar_at=None,
        hourly_actuals=TodayHourlyActualsOut(
            solar_kw=list(nones),
            load_kw=list(nones),
            soc_pct=list(nones),
            grid_import_kw=list(nones),
            grid_export_kw=list(nones),
        ),
        intraday_actuals=[],
    )


def compute_today_savings(
    *,
    site: UserSite,
    samples: Sequence[TelemetrySample],
    engine: LescoCY2026TariffEngine,
    now: datetime,
    month_import_kwh: float = 0.0,
    station_export_override_pkr_per_kwh: float | None = None,
    sems_curve: Mapping[str, Any] | None = None,
) -> TodaySavingsOut:
    """
    Computes live cumulative PKR savings so far today (00:00 PKT -> `now`) split by exact
    seasonal Peak / Off-Peak / Export rates, plus 24-hour actuals for the dashboard PlanChart.
    """
    now_pkt = now.astimezone(PKT_TZ)
    window = engine.get_seasonal_window(now_pkt.month)
    peak_start = int(window.peak_start_hour)
    peak_end = int(window.peak_end_hour)
    rates = marginal_rates(engine, site, month_import_kwh, station_export_override_pkr_per_kwh)

    local_recs = _sample_records(samples, now_pkt)
    sems_recs = _sems_curve_records(sems_curve, now_pkt)

    if local_recs and sems_recs:
        source: TodaySavingsSource = "hybrid"
    elif local_recs:
        source = "live_samples"
    elif sems_recs:
        source = "sems_curve"
    else:
        return _empty_output(now_pkt, peak_start, peak_end, rates)

    df = (
        pl.DataFrame(sems_recs + local_recs, schema=_RECORD_SCHEMA)
        .sort(["minute_of_day", "priority"])
        .unique(subset=["minute_of_day"], keep="last")
        .sort("minute_of_day")
    )

    peak_row = df.sort(["pv_kw", "minute_of_day"], descending=[True, False]).row(0, named=True)
    peak_pv = float(peak_row["pv_kw"])
    if peak_pv > 0.0:
        peak_mod = int(peak_row["minute_of_day"])
        peak_solar_kw: float | None = round(peak_pv, 2)
        peak_solar_at: str | None = f"{peak_mod // 60:02d}:{peak_mod % 60:02d}"
    else:
        peak_mod = -1
        peak_solar_kw = None
        peak_solar_at = None

    # Raw un-averaged intraday points for the live Dashboard "Today" curve:
    # keep full stream when <= 300 rows, otherwise 5-min cadence + exact peak PV, peak load, first & latest points.
    if df.height <= 300:
        sampled = df
    else:
        first_mod = int(df["minute_of_day"][0])
        last_mod = int(df["minute_of_day"][-1])
        peak_load_row = df.sort(["load_kw", "minute_of_day"], descending=[True, False]).row(0, named=True)
        peak_load_mod = int(peak_load_row["minute_of_day"])
        keep_mods = {first_mod, last_mod, peak_load_mod}
        if peak_pv > 0.0:
            keep_mods.add(peak_mod)
        sampled = df.filter(
            (pl.col("minute_of_day") % 5 == 0) | pl.col("minute_of_day").is_in(list(keep_mods))
        ).sort("minute_of_day")

    intraday_actuals: list[TodayIntradayPointOut] = []
    for r in sampled.iter_rows(named=True):
        mod = int(r["minute_of_day"])
        raw_soc = r["soc_pct"]
        soc_opt = (
            None
            if raw_soc is None or (isinstance(raw_soc, float) and math.isnan(raw_soc))
            else round(float(raw_soc), 1)
        )
        intraday_actuals.append(
            TodayIntradayPointOut(
                time=f"{mod // 60:02d}:{mod % 60:02d}",
                minute_of_day=mod,
                solar_kw=round(float(r["pv_kw"]), 3),
                load_kw=round(float(r["load_kw"]), 3),
                grid_import_kw=round(float(r["import_kw"]), 3),
                soc_pct=soc_opt,
            )
        )

    hourly = (
        df.group_by("hour")
        .agg(
            pl.col("pv_kw").mean().alias("pv_kw"),
            pl.col("load_kw").mean().alias("load_kw"),
            pl.col("import_kw").mean().alias("import_kw"),
            pl.col("export_kw").mean().alias("export_kw"),
            pl.col("soc_pct").drop_nans().last().alias("soc_pct"),
        )
        .sort("hour")
    )

    solar_arr: list[float | None] = [None] * 24
    load_arr: list[float | None] = [None] * 24
    soc_arr: list[float | None] = [None] * 24
    imp_arr: list[float | None] = [None] * 24
    exp_arr: list[float | None] = [None] * 24

    peak_avoided = _ZERO
    off_peak_avoided = _ZERO
    export_total = _ZERO
    solar_total = _ZERO
    load_total = _ZERO
    import_total = _ZERO

    current_hour = now_pkt.hour
    current_hour_frac = (now_pkt.minute + now_pkt.second / 60.0) / 60.0

    for row in hourly.iter_rows(named=True):
        h = int(row["hour"])
        if h < 0 or h > current_hour:
            continue
        pv_kw = 0.0 if _is_night_hour(h) else max(0.0, float(row["pv_kw"]))
        load_kw = max(0.0, float(row["load_kw"]))
        imp_kw = max(0.0, float(row["import_kw"]))
        exp_kw = max(0.0, float(row["export_kw"]))
        soc_val = row["soc_pct"]

        solar_arr[h] = round(pv_kw, 3)
        load_arr[h] = round(load_kw, 3)
        imp_arr[h] = round(imp_kw, 3)
        exp_arr[h] = round(exp_kw, 3)
        if soc_val is not None:
            soc_arr[h] = round(float(soc_val), 1)

        elapsed_h = 1.0 if h < current_hour else current_hour_frac
        if elapsed_h <= 0.0:
            continue

        pv_h = pv_kw * elapsed_h
        load_h = load_kw * elapsed_h
        imp_h = imp_kw * elapsed_h
        exp_h = exp_kw * elapsed_h
        avoided_h = max(0.0, load_h - imp_h)

        solar_total += _to_dec_kwh(pv_h)
        load_total += _to_dec_kwh(load_h)
        import_total += _to_dec_kwh(imp_h)
        export_total += _to_dec_kwh(exp_h)

        if peak_start <= h < peak_end:
            peak_avoided += _to_dec_kwh(avoided_h)
        else:
            off_peak_avoided += _to_dec_kwh(avoided_h)

    peak_savings = (peak_avoided * rates.peak_pkr_per_kwh).quantize(_PKR_Q, rounding=ROUND_HALF_EVEN)
    off_peak_savings = (off_peak_avoided * rates.off_peak_pkr_per_kwh).quantize(_PKR_Q, rounding=ROUND_HALF_EVEN)
    export_savings = (export_total * rates.export_pkr_per_kwh).quantize(_PKR_Q, rounding=ROUND_HALF_EVEN)
    saved_so_far = (peak_savings + off_peak_savings + export_savings).quantize(_PKR_Q, rounding=ROUND_HALF_EVEN)
    self_used = peak_avoided + off_peak_avoided

    return TodaySavingsOut(
        date=now_pkt.date().isoformat(),
        as_of=now_pkt.strftime("%H:%M"),
        source=source,
        is_live=True,
        saved_so_far_pkr=_fmt_pkr(saved_so_far),
        peak_avoided_kwh=_fmt_kwh(peak_avoided),
        peak_rate_pkr=_fmt_pkr(rates.peak_pkr_per_kwh),
        peak_savings_pkr=_fmt_pkr(peak_savings),
        off_peak_avoided_kwh=_fmt_kwh(off_peak_avoided),
        off_peak_rate_pkr=_fmt_pkr(rates.off_peak_pkr_per_kwh),
        off_peak_savings_pkr=_fmt_pkr(off_peak_savings),
        export_kwh=_fmt_kwh(export_total),
        export_rate_pkr=_fmt_pkr(rates.export_pkr_per_kwh),
        export_savings_pkr=_fmt_pkr(export_savings),
        self_used_kwh=_fmt_kwh(self_used),
        solar_kwh=_fmt_kwh(solar_total),
        load_kwh=_fmt_kwh(load_total),
        import_kwh=_fmt_kwh(import_total),
        peak_start_hour=peak_start,
        peak_end_hour=peak_end,
        peak_solar_kw=peak_solar_kw,
        peak_solar_at=peak_solar_at,
        hourly_actuals=TodayHourlyActualsOut(
            solar_kw=solar_arr,
            load_kw=load_arr,
            soc_pct=soc_arr,
            grid_import_kw=imp_arr,
            grid_export_kw=exp_arr,
        ),
        intraday_actuals=intraday_actuals,
    )
