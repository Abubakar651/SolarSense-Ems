"""
A site's own history from its logged inverter samples: daily and monthly energy, and grid outages.

Pure functions over samples; the database read and the clock stay with the caller. Energy follows the
recorded dataset's convention: an hour's mean power in kW is that hour's energy in kWh.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, datetime, time, timedelta, timezone
from typing import Any

import numpy as np
import polars as pl

from src.api.insights import MIN_OUTAGE_MINUTES, DailyEnergyOut, MonthlyMeterOut, OutageEventOut
from src.data_engineering.feature_store import PKT_TZ
from src.data_engineering.goodwe_cloud_reader import SEMSAlarmEventDTO
from src.data_engineering.month_to_date import MonthToDateFlowsDTO, compute_month_to_date_flows
from src.forecast.live_forecast import MIN_SAMPLES_PER_HOUR, TelemetrySample
from src.optimizer.lesco_2026_tariff_and_dispatch import LescoCY2026TariffEngine

# A day counts once 22 of its 24 hours are logged; the missing hours are filled pro rata.
MIN_HOURS_PER_DAY = 22
# Polls normally arrive every 5 minutes. A longer silence means logging stopped, so an outage run ends
# at its last sample instead of being stretched over time nobody observed.
MAX_POLL_GAP = timedelta(minutes=15)


def _frame(samples: Sequence[TelemetrySample]) -> pl.DataFrame:
    return pl.DataFrame(
        {
            "at": [s.recorded_at.astimezone(PKT_TZ).replace(tzinfo=None) for s in samples],
            "pv_kw": [s.pv_power_w / 1000.0 for s in samples],
            "load_kw": [s.load_power_w / 1000.0 for s in samples],
            "import_kw": [max(0.0, -s.grid_power_w) / 1000.0 for s in samples],
            "export_kw": [max(0.0, s.grid_power_w) / 1000.0 for s in samples],
        },
        schema={"at": pl.Datetime("us"), "pv_kw": pl.Float64, "load_kw": pl.Float64,
                "import_kw": pl.Float64, "export_kw": pl.Float64},
    )


def hourly_energy(samples: Sequence[TelemetrySample]) -> pl.DataFrame:
    """
    The logged hours (at least MIN_SAMPLES_PER_HOUR polls), oldest first: `hour` (local start, naive), `date`,
    and the hour's mean pv_kw, load_kw, import_kw and export_kw (= its kWh).
    """
    return (
        _frame(samples)
        .with_columns(pl.col("at").dt.truncate("1h").alias("hour"))
        .group_by("hour")
        .agg(pl.len().alias("n"), pl.col("pv_kw", "load_kw", "import_kw", "export_kw").mean())
        .filter(pl.col("n") >= MIN_SAMPLES_PER_HOUR)
        .with_columns(pl.col("hour").dt.date().alias("date"))
        .sort("hour")
    )


def _battery_hours(samples: Sequence[TelemetrySample]) -> pl.DataFrame:
    """The same logged hours as hourly_energy(): `hour`, mean charge_kw and discharge_kw (battery power + is charging)."""
    return (
        pl.DataFrame(
            {
                "at": [s.recorded_at.astimezone(PKT_TZ).replace(tzinfo=None) for s in samples],
                "charge_kw": [max(0.0, s.battery_power_w) / 1000.0 for s in samples],
                "discharge_kw": [max(0.0, -s.battery_power_w) / 1000.0 for s in samples],
            },
            schema={"at": pl.Datetime("us"), "charge_kw": pl.Float64, "discharge_kw": pl.Float64},
        )
        .with_columns(pl.col("at").dt.truncate("1h").alias("hour"))
        .group_by("hour")
        .agg(pl.len().alias("n"), pl.col("charge_kw", "discharge_kw").mean())
        .filter(pl.col("n") >= MIN_SAMPLES_PER_HOUR)
        .select("hour", "charge_kw", "discharge_kw")
    )


def month_to_date_flows(
    samples: Sequence[TelemetrySample], today: date, engine: LescoCY2026TariffEngine
) -> MonthToDateFlowsDTO | None:
    """
    This month's logged grid flows before `today`, split at the tariff's seasonal peak window, or None when
    no hour of the month is logged. Hours the log missed are not in it, so the figures are a lower bound.
    """
    hourly = hourly_energy(samples).filter(
        (pl.col("date") >= today.replace(day=1)) & (pl.col("date") < today)
    ).select(
        pl.col("hour").dt.replace_time_zone("Asia/Karachi").alias("timestamp"),
        pl.col("hour").dt.hour().alias("hour"),
        pl.col("import_kw").alias("grid_import_kw"),
        pl.col("export_kw").alias("grid_export_kw"),
    )
    if hourly.is_empty():
        return None
    return compute_month_to_date_flows(hourly, today.isoformat(), engine)


def daily_energy(samples: Sequence[TelemetrySample], before: date) -> list[DailyEnergyOut]:
    """Complete local days before `before` (normally today), oldest first."""
    if not samples:
        return []
    hourly = (
        hourly_energy(samples)
        .filter(pl.col("date") < before)
        .join(_battery_hours(samples), on="hour", how="left")
    )
    days = (
        hourly.group_by("date")
        .agg(
            pl.len().alias("hours"),
            pl.col("pv_kw", "load_kw", "import_kw", "export_kw", "charge_kw", "discharge_kw").sum(),
        )
        .filter(pl.col("hours") >= MIN_HOURS_PER_DAY)
        .with_columns((24.0 / pl.col("hours")).alias("scale"))
        .sort("date")
    )
    return [
        DailyEnergyOut(
            date=row["date"].isoformat(),
            solar_kwh=round(row["pv_kw"] * row["scale"], 2),
            load_kwh=round(row["load_kw"] * row["scale"], 2),
            import_kwh=round(row["import_kw"] * row["scale"], 2),
            export_kwh=round(row["export_kw"] * row["scale"], 2),
            battery_charged_kwh=round(row["charge_kw"] * row["scale"], 2),
            battery_discharged_kwh=round(row["discharge_kw"] * row["scale"], 2),
        )
        for row in days.iter_rows(named=True)
    ]


def monthly_energy(daily: Sequence[DailyEnergyOut]) -> list[MonthlyMeterOut]:
    """Calendar-month totals of the complete days (the latest month is partial)."""
    months: dict[str, list[float]] = {}
    for d in daily:
        totals = months.setdefault(d.date[:7], [0.0, 0.0, 0.0, 0.0])
        totals[0] += d.solar_kwh
        totals[1] += d.load_kwh
        totals[2] += d.import_kwh
        totals[3] += d.export_kwh
    return [
        MonthlyMeterOut(month=m, pv_kwh=round(t[0], 2), load_kwh=round(t[1], 2),
                        purchased_kwh=round(t[2], 2), sold_kwh=round(t[3], 2))
        for m, t in sorted(months.items())
    ]


def outage_events(samples: Sequence[TelemetrySample]) -> list[OutageEventOut]:
    """
    Runs of blackout samples lasting MIN_OUTAGE_MINUTES or more, oldest first. A run ends at the first
    sample with the grid back, or at its last sample when logging went quiet for longer than MAX_POLL_GAP.
    """
    if not samples:
        return []
    ordered = sorted(samples, key=lambda s: s.recorded_at)
    at = np.array([s.recorded_at.timestamp() for s in ordered], dtype=np.float64)
    down = np.array([s.is_blackout for s in ordered], dtype=bool)
    gap_after = np.append(np.diff(at) > MAX_POLL_GAP.total_seconds(), True)

    events: list[OutageEventOut] = []
    i = 0
    n = len(ordered)
    while i < n:
        if not down[i]:
            i += 1
            continue
        j = i
        while j + 1 < n and down[j + 1] and not gap_after[j]:
            j += 1
        grid_back = j + 1 < n and not gap_after[j]
        end_ts = at[j + 1] if grid_back else at[j]
        minutes = (end_ts - at[i]) / 60.0
        if minutes >= MIN_OUTAGE_MINUTES:
            run = ordered[i : j + 1]
            mean_load_kw = float(np.mean([s.load_power_w for s in run])) / 1000.0
            start = ordered[i].recorded_at.astimezone(PKT_TZ)
            end = datetime.fromtimestamp(end_ts, PKT_TZ)
            events.append(
                OutageEventOut(
                    date=start.date().isoformat(),
                    start=start.strftime("%H:%M"),
                    end=end.strftime("%H:%M"),
                    minutes=round(minutes, 1),
                    energy_kwh=round(mean_load_kw * minutes / 60.0, 3),
                    soc_end_pct=round(run[-1].battery_soc_pct, 1),
                )
            )
        i = j + 1
    return events


def _outage_window_utc(event: OutageEventOut) -> tuple[datetime, datetime]:
    start_local = datetime.combine(date.fromisoformat(event.date), time.fromisoformat(event.start), PKT_TZ)
    start_utc = start_local.astimezone(timezone.utc)
    end_utc = start_utc + timedelta(minutes=max(0.0, event.minutes))
    return start_utc, end_utc


def _parse_curve_tp_utc(tp: Any) -> datetime | None:
    if not isinstance(tp, str) or not tp.strip():
        return None
    text = tp.strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=PKT_TZ).astimezone(timezone.utc)
        except ValueError:
            continue
    return None


def sems_curve_outage_energy(
    curve_data: Mapping[str, Any],
    start_utc: datetime,
    end_utc: datetime,
    *,
    battery_capacity_kwh: float = 5.12,
) -> tuple[float | None, float | None]:
    """
    Computes `(battery_discharge_kwh, soc_end_pct)` for an outage window `[start_utc, end_utc]`
    from a GoodWe SEMS+ `statisticsAndPreV2` intraday curve payload.

    In SEMS+ `statisticsAndPreV2`, `pBat` is positive when discharging (kW), `pConsum` is
    household load (kW), `pSystem` is PV generation (kW), and `soc` is battery state of charge (%).
    """
    series_map: dict[str, list[dict[str, Any]]] = {}
    for entry in curve_data.get("dataList") or []:
        if isinstance(entry, dict) and entry.get("item"):
            series_map[str(entry["item"])] = entry.get("powerData") or []

    def _window_points(item: str) -> list[tuple[datetime, float]]:
        pts: list[tuple[datetime, float]] = []
        for pt in series_map.get(item, []):
            if not isinstance(pt, dict) or pt.get("power") is None:
                continue
            dt = _parse_curve_tp_utc(pt.get("tp"))
            if dt is None or dt < start_utc or dt > end_utc:
                continue
            try:
                pts.append((dt, float(pt["power"])))
            except (TypeError, ValueError):
                continue
        return pts

    bat_pts = _window_points("pBat")
    soc_pts = _window_points("soc")
    minutes = max(0.0, (end_utc - start_utc).total_seconds() / 60.0)
    soc_end_pct = round(soc_pts[-1][1], 1) if soc_pts else None

    if bat_pts and minutes > 0.0:
        # SEMS+ pBat > 0 means battery discharging; clamp negative (charging) values to 0.
        discharge_kw = np.array([max(0.0, val) for _, val in bat_pts], dtype=np.float64)
        energy_kwh = float(np.mean(discharge_kw)) * (minutes / 60.0)
        if energy_kwh > 0.0:
            return round(min(battery_capacity_kwh, energy_kwh), 3), soc_end_pct

    # Fallback: SoC delta if battery power telemetry was zero while SoC actually dropped.
    if len(soc_pts) >= 2:
        soc_drop = max(0.0, soc_pts[0][1] - soc_pts[-1][1])
        if soc_drop > 0.0:
            return round(min(battery_capacity_kwh, (soc_drop / 100.0) * battery_capacity_kwh), 3), soc_end_pct

    load_pts = _window_points("pConsum")
    pv_pts = _window_points("pSystem")
    if load_pts and minutes > 0.0:
        mean_load = float(np.mean([max(0.0, v) for _, v in load_pts]))
        mean_pv = float(np.mean([max(0.0, v) for _, v in pv_pts])) if pv_pts else 0.0
        net_bat_kw = max(0.0, mean_load - mean_pv)
        return round(min(battery_capacity_kwh, net_bat_kw * (minutes / 60.0)), 3), soc_end_pct

    return None, soc_end_pct


def alarm_outage_events(
    alarms: Sequence[SEMSAlarmEventDTO],
    samples: Sequence[TelemetrySample],
    *,
    now: datetime | None = None,
    sems_curves: Mapping[str, Mapping[str, Any]] | None = None,
) -> list[OutageEventOut]:
    """
    Converts SEMS+ `is_grid_loss` alarms lasting >= `MIN_OUTAGE_MINUTES` into `OutageEventOut`.

    When telemetry samples overlap `[started_at, ended_at]`, enriches `energy_kwh` (actual battery
    discharge, falling back to net load minus solar) and `soc_end_pct` from those samples.
    When local samples are absent, enriches from SEMS+ intraday curves (`sems_curves`) if provided;
    otherwise keeps exact alarm timestamps with `energy_kwh=None` and `soc_end_pct=None` (never a
    misleading `0.0 kWh`).
    """
    ref_now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    ordered_samples = sorted(samples, key=lambda s: s.recorded_at)
    out: list[OutageEventOut] = []

    for alarm in sorted(alarms, key=lambda a: a.started_at):
        if not alarm.is_grid_loss:
            continue
        start_utc = alarm.started_at.astimezone(timezone.utc)
        end_utc = alarm.ended_at.astimezone(timezone.utc) if alarm.ended_at is not None else max(start_utc, ref_now)
        minutes = max(alarm.duration_minutes, (end_utc - start_utc).total_seconds() / 60.0)
        if minutes < MIN_OUTAGE_MINUTES:
            continue

        start_local = start_utc.astimezone(PKT_TZ)
        end_local = end_utc.astimezone(PKT_TZ)

        run = [s for s in ordered_samples if start_utc <= s.recorded_at.astimezone(timezone.utc) <= end_utc]
        energy_kwh: float | None = None
        soc_end_pct: float | None = None

        if run:
            # TelemetrySample.battery_power_w is negative when discharging.
            bat_dis_kw = float(np.mean([max(0.0, -s.battery_power_w) for s in run])) / 1000.0
            if bat_dis_kw > 0.0:
                energy_kwh = round(bat_dis_kw * minutes / 60.0, 3)
            else:
                net_load_kw = float(np.mean([max(0.0, s.load_power_w - s.pv_power_w) for s in run])) / 1000.0
                energy_kwh = round(net_load_kw * minutes / 60.0, 3)
            soc_end_pct = round(run[-1].battery_soc_pct, 1)
        elif sems_curves:
            day_curve = sems_curves.get(start_local.date().isoformat())
            if day_curve:
                energy_kwh, soc_end_pct = sems_curve_outage_energy(day_curve, start_utc, end_utc)

        out.append(
            OutageEventOut(
                date=start_local.date().isoformat(),
                start=start_local.strftime("%H:%M"),
                end=end_local.strftime("%H:%M"),
                minutes=round(minutes, 1),
                energy_kwh=energy_kwh,
                soc_end_pct=soc_end_pct,
            )
        )
    return out


def merge_outage_events(
    alarm_events: Sequence[OutageEventOut],
    sample_events: Sequence[OutageEventOut],
    *,
    overlap_tolerance_minutes: float = 15.0,
) -> list[OutageEventOut]:
    """
    Combines alarm-backed and sample-derived outage events, preferring alarm events when
    windows overlap within `overlap_tolerance_minutes`. Sorted oldest first.
    """
    tol = timedelta(minutes=overlap_tolerance_minutes)
    alarm_windows = [_outage_window_utc(e) for e in alarm_events]
    merged = list(alarm_events)
    for sample_event in sample_events:
        s_start, s_end = _outage_window_utc(sample_event)
        overlaps = any(s_start <= a_end + tol and a_start <= s_end + tol for a_start, a_end in alarm_windows)
        if not overlaps:
            merged.append(sample_event)
    merged.sort(key=lambda e: (e.date, e.start))
    return merged
