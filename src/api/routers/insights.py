"""
History for the Outage, Savings, Reports and Panels screens, scoped to the signed-in user's site.

Each answer comes from that site's own logged telemetry; only the site that owns the recorded station
dataset also gets that dataset (src/api/site_insights.py, src/api/site_soiling.py). The rain forecast is
for Lahore.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
from typing import Annotated, Any, TypeVar

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from src.api.backup_estimator import BackupEstimateOut, compute_backup_estimate
from src.api.db.models import utc_now
from src.api.day_curve import DayCurveOut, DayNotFound, day_curve_for_site
from src.api.deps import get_now
from src.api.insights import DatasetUnavailable, EnergyHistoryOut, OutageHistoryOut, SiteSoilingOut
from src.api.rain_forecast import RainForecastOut, RainForecastService, RainUnavailable
from src.api.site_insights import energy_for_site, outages_for_site, with_tariff
from src.api.site_samples import SiteSampleCache
from src.api.site_soiling import SiteSoilingService, SoilingCollectingError
from src.api.telemetry_history import hourly_energy
from src.api.telemetry_logger import fetch_site_telemetry, load_alarms
from src.api.today_actuals import TodaySavingsOut, compute_today_savings
from src.api.user_site import MySite
from src.data_engineering.feature_store import PKT_TZ
from src.data_engineering.goodwe_cloud_reader import SEMSAlarmEventDTO
from src.forecast.live_forecast import TelemetrySample, WeatherUnavailable
from src.soiling.live_model import MIN_FIT_DAYS

router = APIRouter(prefix="/api/insights", tags=["Insights"])

HISTORY_WINDOW = timedelta(days=400)

_T = TypeVar("_T")

Now = Annotated[datetime, Depends(get_now)]


async def _load(loader: Callable[[], _T]) -> _T:
    # The first call reads CSVs and the site's samples (cached afterwards), so keep it off the event loop.
    try:
        return await run_in_threadpool(loader)
    except DatasetUnavailable:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="data_unavailable") from None


def _site_samples(request: Request, site: MySite) -> list[TelemetrySample]:
    cache: SiteSampleCache = request.app.state.site_samples
    now = utc_now()
    return cache.samples(site.site_id, now - HISTORY_WINDOW, now)


def _site_alarms(request: Request, site: MySite, now: datetime) -> list[SEMSAlarmEventDTO]:
    return load_alarms(request.app.state.read_session_factory, site.site_id, now - HISTORY_WINDOW, now)


_SEMS_CURVE_TODAY_TTL = timedelta(minutes=5)
_SEMS_TODAY_SAVINGS_TTL = timedelta(seconds=60)
_MAX_ENRICH_DATES = 7


async def _fetch_missing_sems_curves(
    request: Request,
    site: MySite,
    alarms: list[SEMSAlarmEventDTO],
    samples: list[TelemetrySample],
    now: datetime,
) -> dict[str, dict[str, Any]]:
    """
    For recent station grid-loss alarms that have no overlapping local `inverter_samples`,
    fetches the SEMS+ `statisticsAndPreV2` intraday curve (cached per date) so `/outage`
    reports real battery discharge kWh instead of `0.0 kWh`.
    """
    reader = getattr(request.app.state, "sems_cloud_reader", None)
    if not site.is_station or reader is None or not alarms:
        return {}

    now_utc = now.astimezone(timezone.utc)
    today_iso = now_utc.astimezone(PKT_TZ).date().isoformat()

    # Find recent grid-loss alarms (>= 15 min) missing local telemetry overlap.
    missing_dates: list[str] = []
    seen_dates: set[str] = set()
    for alarm in sorted(alarms, key=lambda a: a.started_at, reverse=True):
        if not alarm.is_grid_loss:
            continue
        start_utc = alarm.started_at.astimezone(timezone.utc)
        end_utc = alarm.ended_at.astimezone(timezone.utc) if alarm.ended_at is not None else max(start_utc, now_utc)
        if max(alarm.duration_minutes, (end_utc - start_utc).total_seconds() / 60.0) < 15.0:
            continue
        has_sample = any(start_utc <= s.recorded_at.astimezone(timezone.utc) <= end_utc for s in samples)
        if has_sample:
            continue
        d_iso = start_utc.astimezone(PKT_TZ).date().isoformat()
        if d_iso not in seen_dates:
            seen_dates.add(d_iso)
            missing_dates.append(d_iso)
            if len(missing_dates) >= _MAX_ENRICH_DATES:
                break

    if not missing_dates:
        return {}

    cache: dict[str, tuple[dict[str, Any], datetime]] = getattr(request.app.state, "sems_outage_curve_cache", None)
    if cache is None:
        cache = {}
        request.app.state.sems_outage_curve_cache = cache

    result: dict[str, dict[str, Any]] = {}
    to_fetch: list[str] = []
    for d_iso in missing_dates:
        entry = cache.get(d_iso)
        if entry is not None:
            payload, fetched_at = entry
            if d_iso != today_iso or (now_utc - fetched_at) < _SEMS_CURVE_TODAY_TTL:
                result[d_iso] = payload
                continue
        to_fetch.append(d_iso)

    if to_fetch:
        fetched = await asyncio.gather(
            *(reader.fetch_day_power_curve(d_iso) for d_iso in to_fetch),
            return_exceptions=True,
        )
        for d_iso, payload in zip(to_fetch, fetched):
            if isinstance(payload, dict) and payload.get("dataList"):
                cache[d_iso] = (payload, now_utc)
                result[d_iso] = payload

    return result


@router.get("/outages", response_model=OutageHistoryOut)
async def get_outage_history(request: Request, site: MySite, now: Now) -> OutageHistoryOut:
    """Grid outages of 15 minutes or more at the user's site, oldest first."""
    samples, alarms = await _load(lambda: (_site_samples(request, site), _site_alarms(request, site, now)))
    sems_curves = await _fetch_missing_sems_curves(request, site, alarms, samples, now)
    return await _load(
        lambda: outages_for_site(
            site,
            samples,
            alarms=alarms,
            now=now,
            sems_curves=sems_curves,
        )
    )


@router.get("/backup-estimate", response_model=BackupEstimateOut)
async def get_backup_estimate(request: Request, site: MySite, now: Now) -> BackupEstimateOut:
    """
    Hybrid seasonal blackout-aware Time-to-Empty (TTE) backup runtime estimate
    for the signed-in user's site (Victron/Tesla smoothing + HEMS forward integral).
    """
    samples, alarms = await _load(lambda: (_site_samples(request, site), _site_alarms(request, site, now)))
    sems_curves = await _fetch_missing_sems_curves(request, site, alarms, samples, now)
    outage_history = await _load(
        lambda: outages_for_site(site, samples, alarms=alarms, now=now, sems_curves=sems_curves)
    )

    live_tel = None
    try:
        live_tel = await fetch_site_telemetry(
            serial=site.inverter_serial,
            cloud_reader=getattr(request.app.state, "sems_cloud_reader", None),
        )
    except Exception:
        live_tel = None

    plan_load_kw: list[float] | None = None
    plan_soc_pct: float | None = None
    live_plan_svc = getattr(request.app.state, "live_plan", None)
    if live_plan_svc is not None:
        try:
            inputs = await live_plan_svc.inputs(site)
            scale = site.sizes.pv_kwp / 7.02 if site.sizes.pv_kwp > 0 else 1.0
            plan_load_kw = [float(x) * scale for x in inputs.forecast.load_kw]
            if inputs.initial_soc is not None:
                plan_soc_pct = float(inputs.initial_soc.pct)
        except Exception:
            plan_load_kw = None

    battery_kwh = float(site.sizes.battery_kwh)
    reserve_kwh = battery_kwh * (float(site.sizes.reserve_pct) / 100.0)

    return await run_in_threadpool(
        lambda: compute_backup_estimate(
            battery_kwh=battery_kwh,
            reserve_kwh=reserve_kwh,
            events=outage_history.events,
            samples=samples,
            now=now,
            live_soc_pct=live_tel.battery_soc_pct if live_tel is not None else None,
            live_soh_pct=live_tel.battery_soh_pct if live_tel is not None else None,
            live_temp_c=live_tel.battery_temp_c if live_tel is not None else None,
            live_house_kw=(live_tel.house_consumption_w / 1000.0) if live_tel is not None else None,
            live_backup_kw=(
                (live_tel.backup_power_w / 1000.0)
                if live_tel is not None and live_tel.backup_power_w is not None
                else None
            ),
            live_solar_kw=(live_tel.total_pv_power_w / 1000.0) if live_tel is not None else None,
            is_blackout=bool(live_tel.is_blackout) if live_tel is not None else False,
            plan_load_kw=plan_load_kw,
            plan_soc_pct=plan_soc_pct,
        )
    )


@router.get("/today-savings", response_model=TodaySavingsOut)
async def get_today_savings(request: Request, site: MySite, now: Now) -> TodaySavingsOut:
    """
    Live cumulative PKR saved so far today (00:00 PKT -> now) split by exact seasonal
    Peak/Off-Peak/Export marginal rates, plus 24-hour actuals for the dashboard Today chart.
    """
    now_utc = now.astimezone(timezone.utc)
    now_pkt = now_utc.astimezone(PKT_TZ)
    today_start_utc = datetime(now_pkt.year, now_pkt.month, now_pkt.day, tzinfo=PKT_TZ).astimezone(timezone.utc)
    month_start_utc = datetime(now_pkt.year, now_pkt.month, 1, tzinfo=PKT_TZ).astimezone(timezone.utc)
    today_iso = now_pkt.date().isoformat()

    def _load_today_and_month() -> tuple[list[TelemetrySample], float]:
        cache: SiteSampleCache = request.app.state.site_samples
        month_samples = cache.samples(site.site_id, month_start_utc, now_utc)
        today_samples = [s for s in month_samples if s.recorded_at.astimezone(timezone.utc) >= today_start_utc]
        month_import_kwh = 0.0
        if month_samples:
            hourly_df = hourly_energy(month_samples)
            if not hourly_df.is_empty():
                month_import_kwh = float(hourly_df["import_kw"].sum())
        return today_samples, month_import_kwh

    today_samples, month_import_kwh = await _load(_load_today_and_month)

    sems_curve: dict[str, Any] | None = None
    reader = getattr(request.app.state, "sems_cloud_reader", None)
    if site.is_station and reader is not None:
        cache_entry: tuple[str, dict[str, Any], datetime] | None = getattr(
            request.app.state, "sems_today_curve_cache", None
        )
        if cache_entry is not None:
            cached_date, cached_payload, fetched_at = cache_entry
            if cached_date == today_iso and (now_utc - fetched_at) < _SEMS_TODAY_SAVINGS_TTL:
                sems_curve = cached_payload
        if sems_curve is None:
            try:
                payload = await reader.fetch_day_power_curve(today_iso)
                if isinstance(payload, dict) and payload.get("dataList"):
                    sems_curve = payload
                    request.app.state.sems_today_curve_cache = (today_iso, payload, now_utc)
            except Exception:
                sems_curve = None

    valuation = request.app.state.site_soiling.valuation
    return await run_in_threadpool(
        lambda: compute_today_savings(
            site=site,
            samples=today_samples,
            engine=valuation.engine,
            now=now,
            month_import_kwh=month_import_kwh,
            station_export_override_pkr_per_kwh=valuation.station_export_override_pkr_per_kwh,
            sems_curve=sems_curve,
        )
    )


@router.get("/day-curve", response_model=DayCurveOut)
async def get_day_curve(
    request: Request, site: MySite, day: Annotated[date | None, Query(alias="date")] = None
) -> DayCurveOut:
    """
    One day's PV, load, battery (+ charging), grid (+ exporting) and battery level at the user's site, with the
    day's peaks and every day available. Defaults to the latest day; 404 day_not_found for a day it has none for.
    """
    try:
        return await _load(lambda: day_curve_for_site(site, _site_samples(request, site), day))
    except DayNotFound:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="day_not_found") from None


@router.get("/energy", response_model=EnergyHistoryOut)
async def get_energy_history(request: Request, site: MySite) -> EnergyHistoryOut:
    """
    The user's daily solar/load/import/export energy and monthly totals (last 12 months), with the rates the
    tariff engine values it at and the latest month's bill estimate, both at the user's saved tariff.
    """
    today = utc_now().astimezone(PKT_TZ).date()
    valuation = request.app.state.site_soiling.valuation

    def load() -> EnergyHistoryOut:
        samples = _site_samples(request, site)
        history = energy_for_site(site, samples, today)
        return with_tariff(
            history, site, samples, valuation.engine, valuation.station_export_override_pkr_per_kwh
        )

    return await _load(load)


@router.get("/soiling", response_model=SiteSoilingOut)
async def get_soiling_history(request: Request, site: MySite, now: Now) -> SiteSoilingOut | JSONResponse:
    """
    The site's dust model since its latest clean event (a recorded wash, or washing rain): fitted to its own
    logged output, or the station's recorded model until its own has enough days. While the live model is
    still collecting days it answers 404 with detail "soiling_collecting" and the progress:
    {"detail", "clean_event": "wash"|"rain"|null, "clean_date": YYYY-MM-DD|null, "logged_days_since_clean",
    "days_needed"}. 503 weather_unavailable when the sunlight data can't be fetched.
    """
    service: SiteSoilingService = request.app.state.site_soiling
    try:
        soiling, _weather = await service.soiling(site, now)
    except SoilingCollectingError as exc:
        clean = exc.collecting.clean
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content={
                "detail": "soiling_collecting",
                "clean_event": clean.kind if clean else None,
                "clean_date": clean.day.isoformat() if clean else None,
                "logged_days_since_clean": exc.collecting.fit_days,
                "days_needed": MIN_FIT_DAYS,
            },
        )
    except WeatherUnavailable:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="weather_unavailable") from None
    except DatasetUnavailable:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="data_unavailable") from None
    return soiling


@router.get("/rain", response_model=RainForecastOut)
async def get_rain_forecast(request: Request) -> RainForecastOut:
    """Days until rain heavy enough to wash the panels (Lahore forecast)."""
    service: RainForecastService = request.app.state.rain_forecast
    try:
        return await service.forecast(utc_now().astimezone(PKT_TZ).date())
    except RainUnavailable:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="rain_forecast_unavailable") from None
