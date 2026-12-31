"""
Hybrid Seasonal Blackout-Aware Time-to-Empty (TTE) Backup Estimator
==================================================================
Combines commercial EMS practices (Victron moving-average TTG down to the
discharge floor, Tesla/Enphase rolling load & UI bounds, SOH/cold-temp derating)
with academic HEMS forward hour-by-hour integration over the site's seasonal
blackout load profile and LightGBM load shape.

Hardware basis (GoodWe GW10K-ES-C10 / ES Uniq + 5.12 kWh LiFePO4):
- Max battery-to-AC efficiency: 95.5% (conservative 0.95 used below).
- Active backup inverter tare loss: 30-40 W (0.04 kW used; sleep standby < 10 W).
- LiFePO4 Peukert exponent ~1.01 (virtually flat capacity vs. discharge rate),
  so seasonal blackout load shape, SOH, and cold-temp derating dominate accuracy.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import math
from typing import Literal, Optional

import numpy as np
from pydantic import BaseModel

from src.api.insights import OutageEventOut
from src.data_engineering.feature_store import PKT_TZ
from src.forecast.live_forecast import TelemetrySample

INVERTER_TARE_KW = 0.04
DISCHARGE_EFFICIENCY = 0.95
MAX_DISPLAY_HOURS = 24.0
MIN_DISPLAY_HOURS = 0.5
RECENCY_HALF_LIFE_DAYS = 45.0
MIN_SEASON_EVENTS = 3

SeasonName = Literal["Winter", "Spring/Autumn", "Summer"]
BackupMode = Literal["blackout_live", "grid_connected", "plan_fallback"]


def season_of(month: int) -> SeasonName:
    """Maps calendar month (1-12) to Lahore residential blackout load season."""
    if month in (12, 1, 2):
        return "Winter"
    if month in (5, 6, 7, 8, 9):
        return "Summer"
    return "Spring/Autumn"


def temp_capacity_factor(temp_c: float | None) -> float:
    """Mild LiFePO4 cold-temperature usable capacity derating below 15 °C."""
    if temp_c is None or temp_c >= 15.0:
        return 1.0
    return max(0.75, 1.0 - (15.0 - temp_c) * 0.01)


@dataclass(frozen=True, slots=True)
class SeasonalBlackoutProfile:
    """Recency-weighted empirical blackout battery load quantiles for one season."""

    season: SeasonName
    median_kw: float
    p80_kw: float
    p30_kw: float
    shed_ratio: float
    event_count: int


def _weighted_quantile(values: np.ndarray, weights: np.ndarray, q: float) -> float:
    """Computes weighted quantile q in [0, 1] for 1D positive float arrays."""
    order = np.argsort(values)
    v_sorted = values[order]
    w_sorted = weights[order]
    cdf = np.cumsum(w_sorted)
    total = float(cdf[-1])
    if total <= 0.0:
        return float(np.median(v_sorted))
    target = q * total
    idx = int(np.searchsorted(cdf, target, side="left"))
    idx = min(max(idx, 0), len(v_sorted) - 1)
    return float(v_sorted[idx])


def _clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, value))


def build_seasonal_blackout_profile(
    events: Sequence[OutageEventOut],
    samples: Sequence[TelemetrySample],
    now: datetime,
) -> SeasonalBlackoutProfile:
    """
    Builds a recency-weighted blackout discharge profile for the current season.

    Falls back to all-season events if fewer than `MIN_SEASON_EVENTS` exist in the
    current season, and to conservative residential defaults when no outage history
    with energy telemetry exists.
    """
    now_pkt = now.astimezone(PKT_TZ)
    today = now_pkt.date()
    current_season = season_of(now_pkt.month)

    all_rows: list[tuple[date, float, SeasonName]] = []
    for ev in events:
        if ev.energy_kwh is None or ev.energy_kwh <= 0.0 or ev.minutes < 15.0:
            continue
        try:
            ev_date = date.fromisoformat(ev.date[:10])
        except ValueError:
            continue
        avg_kw = float(ev.energy_kwh) / (float(ev.minutes) / 60.0)
        if avg_kw <= 0.0:
            continue
        all_rows.append((ev_date, avg_kw, season_of(ev_date.month)))

    season_rows = [row for row in all_rows if row[2] == current_season]
    selected = season_rows if len(season_rows) >= MIN_SEASON_EVENTS else all_rows

    if not selected:
        return SeasonalBlackoutProfile(
            season=current_season,
            median_kw=0.50,
            p80_kw=0.75,
            p30_kw=0.35,
            shed_ratio=0.85,
            event_count=0,
        )

    decay = math.log(2.0) / RECENCY_HALF_LIFE_DAYS
    vals = np.array([row[1] for row in selected], dtype=np.float64)
    ages = np.array([max(0, (today - row[0]).days) for row in selected], dtype=np.float64)
    weights = np.exp(-decay * ages)

    p30_kw = _weighted_quantile(vals, weights, 0.30)
    median_kw = _weighted_quantile(vals, weights, 0.50)
    p80_kw = _weighted_quantile(vals, weights, 0.80)

    # Empirical blackout shedding ratio vs normal grid-connected load (last 30 days).
    cutoff_utc = now.astimezone(timezone.utc) - timedelta(days=30)
    normal_loads = [
        s.load_power_w / 1000.0
        for s in samples
        if not s.is_blackout and s.load_power_w > 0.0 and s.recorded_at.astimezone(timezone.utc) >= cutoff_utc
    ]
    if normal_loads:
        normal_mean_kw = float(np.mean(normal_loads))
        shed_ratio = _clamp(median_kw / normal_mean_kw, 0.40, 1.15) if normal_mean_kw > 0.0 else 0.85
    else:
        shed_ratio = 0.85

    return SeasonalBlackoutProfile(
        season=current_season,
        median_kw=round(median_kw, 3),
        p80_kw=round(max(p80_kw, median_kw), 3),
        p30_kw=round(min(p30_kw, median_kw), 3),
        shed_ratio=round(shed_ratio, 3),
        event_count=len(selected),
    )


def recent_moving_avg_kw(
    samples: Sequence[TelemetrySample],
    now: datetime,
    *,
    is_blackout: bool,
) -> Optional[float]:
    """
    Victron/Enphase-style moving average load filter:
    - During active blackout: mean battery discharge over the last 10 minutes.
    - While grid-connected: mean household load over the last 15 minutes.
    """
    window = timedelta(minutes=10 if is_blackout else 15)
    now_utc = now.astimezone(timezone.utc)
    cutoff_utc = now_utc - window

    vals: list[float] = []
    for s in samples:
        ts = s.recorded_at.astimezone(timezone.utc)
        if ts < cutoff_utc or ts > now_utc + timedelta(minutes=2):
            continue
        if is_blackout:
            vals.append(max(0.0, -s.battery_power_w) / 1000.0)
        elif s.load_power_w > 0.0:
            vals.append(s.load_power_w / 1000.0)

    if not vals:
        return None
    return float(np.mean(vals))


def simulate_backup_tte_hours(
    usable_kwh: float,
    hourly_loads_kw: Sequence[float],
    *,
    tare_kw: float = INVERTER_TARE_KW,
    efficiency: float = DISCHARGE_EFFICIENCY,
    max_hours: float = MAX_DISPLAY_HOURS,
) -> float:
    """
    Forward hour-by-hour HEMS Time-to-Empty (TTE) integral until usable energy
    reaches zero above the emergency reserve floor.
    """
    remaining = max(0.0, usable_kwh * efficiency)
    if remaining <= 0.0 or not hourly_loads_kw:
        return 0.0

    elapsed = 0.0
    n_hours = len(hourly_loads_kw)
    limit = int(max_hours)
    for h in range(limit):
        draw = max(0.05, float(hourly_loads_kw[h % n_hours])) + tare_kw
        if remaining <= draw:
            elapsed += remaining / draw
            return min(max_hours, elapsed)
        remaining -= draw
        elapsed += 1.0
    return max_hours


class BackupEstimateOut(BaseModel):
    hours: float
    hours_min: float
    hours_max: float
    display_hours: str
    range_label: str
    basis_label: str
    mode: BackupMode
    season: SeasonName
    seasonal_blackout_kw: float
    live_load_kw: float
    soc_pct: int
    soh_pct: float
    temp_factor: float
    event_count: int
    solar_offset_active: bool


def _format_display_hours(hours: float) -> str:
    if hours >= MAX_DISPLAY_HOURS:
        return ">24"
    if 0.0 < hours < MIN_DISPLAY_HOURS:
        return "<0.5"
    return f"{hours:.1f}"


def compute_backup_estimate(
    *,
    battery_kwh: float,
    reserve_kwh: float,
    events: Sequence[OutageEventOut],
    samples: Sequence[TelemetrySample],
    now: datetime,
    live_soc_pct: float | None = None,
    live_soh_pct: float | None = None,
    live_temp_c: float | None = None,
    live_house_kw: float | None = None,
    live_backup_kw: float | None = None,
    live_solar_kw: float | None = None,
    is_blackout: bool = False,
    plan_load_kw: Sequence[float] | None = None,
    plan_soc_pct: float | None = None,
) -> BackupEstimateOut:
    """Computes hybrid seasonal blackout-aware backup runtime with P30-P80 uncertainty bounds."""
    now_pkt = now.astimezone(PKT_TZ)
    start_h = now_pkt.hour
    profile = build_seasonal_blackout_profile(events, samples, now)

    has_live_soc = live_soc_pct is not None
    if has_live_soc:
        soc_pct_val = _clamp(float(live_soc_pct), 0.0, 100.0)
        mode: BackupMode = "blackout_live" if is_blackout else "grid_connected"
    else:
        soc_pct_val = _clamp(float(plan_soc_pct if plan_soc_pct is not None else 50.0), 0.0, 100.0)
        mode = "plan_fallback"

    soh_pct_val = _clamp(float(live_soh_pct), 50.0, 100.0) if live_soh_pct is not None and live_soh_pct > 0 else 100.0
    t_factor = temp_capacity_factor(live_temp_c)

    effective_cap_kwh = battery_kwh * (soh_pct_val / 100.0) * t_factor
    usable_kwh = max(0.0, (soc_pct_val / 100.0) * effective_cap_kwh - reserve_kwh)

    ma_kw = recent_moving_avg_kw(samples, now, is_blackout=is_blackout) if has_live_soc else None
    if is_blackout:
        raw_live = ma_kw if (ma_kw is not None and ma_kw > 0.02) else (
            live_backup_kw if (live_backup_kw is not None and live_backup_kw > 0.02) else (
                live_house_kw if (live_house_kw is not None and live_house_kw > 0.02) else profile.median_kw
            )
        )
    elif live_backup_kw is not None and live_backup_kw > 0.02:
        raw_live = live_backup_kw
    elif ma_kw is not None and ma_kw > 0.02:
        raw_live = ma_kw
    elif live_house_kw is not None and live_house_kw > 0.02:
        raw_live = live_house_kw
    elif plan_load_kw and len(plan_load_kw) == 24:
        raw_live = float(plan_load_kw[start_h]) * profile.shed_ratio
    else:
        raw_live = profile.median_kw

    live_load_kw = max(0.05, float(raw_live))
    has_plan_shape = plan_load_kw is not None and len(plan_load_kw) == 24
    lo_clamp = 0.5 * profile.median_kw
    hi_clamp = max(profile.p80_kw * 1.25, 1.5)

    hourly_expected: list[float] = []
    hourly_upper: list[float] = []
    hourly_lower: list[float] = []

    p80_ratio = max(1.15, profile.p80_kw / profile.median_kw) if profile.median_kw > 0.0 else 1.25
    p30_ratio = min(0.90, profile.p30_kw / profile.median_kw) if profile.median_kw > 0.0 else 0.80

    for k in range(int(MAX_DISPLAY_HOURS)):
        if k == 0:
            base_k = live_load_kw if is_blackout else (0.60 * live_load_kw + 0.40 * profile.median_kw)
        elif has_plan_shape:
            assert plan_load_kw is not None
            shape_kw = float(plan_load_kw[(start_h + k) % 24]) * profile.shed_ratio
            blended = 0.50 * shape_kw + 0.50 * profile.median_kw
            base_k = _clamp(blended, lo_clamp, hi_clamp)
        else:
            base_k = profile.median_kw

        hourly_expected.append(base_k)
        hourly_upper.append(max(base_k * 1.15, profile.p80_kw if k > 0 else base_k * p80_ratio))
        hourly_lower.append(max(0.05, min(base_k * 0.88, profile.p30_kw if k > 0 else base_k * p30_ratio)))

    raw_expected = simulate_backup_tte_hours(usable_kwh, hourly_expected)
    raw_min = simulate_backup_tte_hours(usable_kwh, hourly_upper)
    raw_max = simulate_backup_tte_hours(usable_kwh, hourly_lower)

    hours_min = round(min(raw_min, raw_expected), 1)
    hours_expected = round(raw_expected, 1)
    hours_max = round(max(raw_max, raw_expected), 1)

    display_hours = _format_display_hours(hours_expected)
    if hours_min >= MAX_DISPLAY_HOURS:
        range_label = ">24 h"
    elif hours_max >= MAX_DISPLAY_HOURS:
        range_label = f"{hours_min:.1f}–24+ h"
    else:
        range_label = f"{hours_min:.1f}–{hours_max:.1f} h"

    soc_int = int(round(soc_pct_val))
    solar_offset_active = bool(live_solar_kw is not None and live_solar_kw > 0.15)
    solar_note = " · +solar" if solar_offset_active else ""
    basis_label = (
        f"{range_label} · {profile.season} blackout avg {profile.median_kw:.2f} kW · {soc_int}% SoC{solar_note}"
    )

    return BackupEstimateOut(
        hours=hours_expected,
        hours_min=hours_min,
        hours_max=hours_max,
        display_hours=display_hours,
        range_label=range_label,
        basis_label=basis_label,
        mode=mode,
        season=profile.season,
        seasonal_blackout_kw=profile.median_kw,
        live_load_kw=round(live_load_kw, 3),
        soc_pct=soc_int,
        soh_pct=round(soh_pct_val, 1),
        temp_factor=round(t_factor, 3),
        event_count=profile.event_count,
        solar_offset_active=solar_offset_active,
    )
