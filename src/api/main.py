"""
SolarSense EMS — High-Performance Compute API Gateway
=====================================================
Production-grade FastAPI application bridging columnar memory, LightGBM forecasters,
and HiGHS MILP solver to the Next.js frontend and Phase 2 AI Agents.

Architectural Guarantees:
1. Singleton Lifespan State: Repository and warmed solver loaded once at boot; zero per-request disk I/O.
2. Non-Blocking Compute: CPU-bound MILP solves offloaded to Starlette worker threadpool.
3. Sub-5ms Slicing: Directly serves frozen 24h simulation vectors via resident Arrow hash indexing.
4. Server-Sent Events (SSE): Streams multi-day rolling backtest frames at 60 FPS client rate.
"""

from __future__ import annotations

import asyncio
import base64
from contextlib import asynccontextmanager, suppress
from datetime import date, datetime, timedelta
from decimal import Decimal
from functools import partial
from io import BytesIO
import json
from pathlib import Path
import threading
import time
from typing import Annotated, Any, AsyncGenerator, Dict, Optional

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
import httpx
import polars as pl
from starlette.concurrency import run_in_threadpool

from src.api.core.config import load_settings
from src.api.core.rate_limit import RateLimiter
from src.api.db.models import utc_now
from src.api.db.session import create_db_engine, create_read_session_factory, create_session_factory
from src.api.daily_brief import compose_brief, rain_outlook, site_dust, tariff_facts
from src.api.deps import TokenVersionCache, authenticate_request, get_now, public
from src.api.live_plan import LivePlanService
from src.api.rain_forecast import RainForecastService, RainUnavailable
from src.api.recent_weather import FORECAST_DAYS, PAST_DAYS, RecentWeatherService
from src.api.site_samples import SiteSampleCache
from src.api.site_soiling import SiteSoilingService, Valuation
from src.api.site_sizing import OptimizerPool, SiteSizes, battery_for, scale_solar
from src.api.site_soiling import EXPORT_SHARE_DAYS, export_share, lost_kwh_value_pkr
from src.api.telemetry_history import daily_energy
from src.api.mail.sender import ConsoleEmailSender, EmailSender, ResendEmailSender
from src.api.telemetry_logger import (
    InverterNotConfiguredError,
    InverterSerialMismatchError,
    fetch_site_telemetry,
    load_alarms,
    load_samples,
    meter_day_baseline,
    resolve_today_grid_energy,
    run_inverter_logger,
)
from src.api.weather_service import LiveWeatherOut, LiveWeatherService
from src.api.user_site import MySite, UserSite
from src.api.insights import DatasetUnavailable
from src.api.site_soiling import SoilingCollectingError
from src.forecast.retrain_pipeline import load_latest_retrain_report, run_ml_retrain_scheduler
from src.vision.roi_detector import (
    STATION_904A_EXCLUSION_POLYGONS,
    STATION_904A_LOCKED_ROI,
    STATION_904A_PANEL_POLYGONS,
)
from src.vision.soiling_fusion import (
    ElectricalPRContext,
    StreamTemporalSmoother,
    fuse_visual_and_electrical,
    pr_loss_pct_from_curve,
)
from src.api.routers import account as account_router
from src.api.routers import alerts as alerts_router
from src.api.routers import auth as auth_router
from src.api.routers import insights as insights_router
from src.api.routers import panels as panels_router
from src.api.schemas import (
    AgentAdvisoryRequest,
    AgentAdvisoryResponse,
    BillEstimateRequest,
    BillEstimateResponse,
    DailyBriefResponse,
    DateBoundsResponse,
    HealthResponse,
    InverterLiveResponse,
    LivePlanRequest,
    LivePlanResponse,
    Lesco2026OptimizeRequest,
    Lesco2026OptimizeResponse,
    OptimizationRequest,
    OptimizationResponse,
    PeakWindowResponse,
    PresetDateItem,
    ProsumerCompareRequest,
    ProsumerCompareResponse,
    ProsumerSettlementItem,
    SimulationWindowResponse,
    SoilingStatusResponse,
    VisionInspectRequest,
    VisionInspectResponse,
    VisionSampleItem,
    VisionSamplesResponse,
)
from src.data_engineering.feature_store import (
    PKT_TZ,
    EMSDataRepository,
    TariffPolicy,
)
from src.data_engineering.goodwe_cloud_reader import GoodWeCloudReader
from src.optimizer.milp_solver import (
    BESSConfig,
    DispatchResultDTO,
    MILPBatteryOptimizer,
)
from src.optimizer.lesco_2026_tariff_and_dispatch import (
    ConsumerCategory2026,
    Lesco2026BatteryDispatchOptimizer,
    LescoCY2026TariffEngine,
    ProsumerRegime2026,
)
from src.optimizer.station_profile import StationProfile, load_station_profile
from src.data_engineering.month_to_date import compute_month_to_date_flows, trailing_export_share
from src.soiling.loss_calculator import SolarPlantLossCalculator
from src.forecast.live_forecast import HISTORY_HOURS, HistoryNotLogged, WeatherUnavailable
from src.forecast.train_solar_pv import RESIDENTIAL_ARRAY_KWP
from src.forecast.weather_client import (
    fetch_lahore_daily_rain,
    fetch_lahore_day_forecast,
    fetch_lahore_recent_weather,
)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SOILING_CSV_PATH = PROJECT_ROOT / "data" / "processed" / "soiling" / "soiling_analysis_lahore.csv"
PANEL_TEST_DIR = PROJECT_ROOT / "data" / "processed" / "panel_images" / "solarsense_master_v1" / "test"

# Read once at import: a missing JWT secret, database URL or email key stops the server from starting.
SETTINGS = load_settings()

Now = Annotated[datetime, Depends(get_now)]


def _load_soiling_lookup(csv_path: Path) -> Dict[str, Dict[str, Any]]:
    """Loads calibrated Lahore residential soiling table into an O(1) date lookup map."""
    if not csv_path.exists():
        return {}
    df = pl.read_csv(csv_path).rechunk()
    return {str(row["date"]): row for row in df.to_dicts()}


@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    Singleton Lifespan State Initializer.
    Loads master dataset into contiguous memory with Station LHR-RES-01 / 904-A JT
    residential policy (LESCO A-1 ToU & Net-Metering, 10.0 kW sanctioned load) and
    pre-warms CVXPY DPP parameters once at startup for 5.12 kWh LiFePO4 BESS.
    """
    residential_policy = TariffPolicy.lesco_a1_residential()
    bess_config = BESSConfig.station_904a_residential()
    repo = EMSDataRepository(policy=residential_policy)
    repo.warm_forecasters()
    optimizer = MILPBatteryOptimizer(bess=bess_config, policy=residential_policy)
    optimizer.warm_up()

    app.state.repo = repo
    app.state.optimizer = optimizer
    # CY 2026 LESCO tariff engine + customer station profile + cached-DPP dispatch optimizer
    station_profile = load_station_profile()
    app.state.station_profile = station_profile
    lesco_engine = LescoCY2026TariffEngine()
    app.state.lesco_engine = lesco_engine
    app.state.loss_calculator = SolarPlantLossCalculator()
    app.state.soiling_map = _load_soiling_lookup(SOILING_CSV_PATH)
    app.state.vision_monitor = None
    app.state.vision_lock = threading.Lock()
    app.state.vision_smoother = StreamTemporalSmoother(alpha=0.25, hysteresis_margin=0.06)
    cloud_cfg = SETTINGS.sems_cloud_config()
    app.state.sems_cloud_reader = GoodWeCloudReader(cloud_cfg) if cloud_cfg is not None else None

    init_account_state(app)

    app.state.site_samples = SiteSampleCache(partial(load_samples, app.state.read_session_factory), utc_now)
    weather_client = httpx.AsyncClient()
    app.state.live_plan = LivePlanService(
        repo=repo,
        load_samples=app.state.site_samples.samples,
        fetch_weather=partial(fetch_lahore_day_forecast, weather_client),
        clock=utc_now,
        tariff_engine=lesco_engine,
        load_alarms=partial(load_alarms, app.state.read_session_factory),
    )
    app.state.weather_service = LiveWeatherService(
        weather_client,
        sems_reader=app.state.sems_cloud_reader,
    )
    app.state.rain_forecast = RainForecastService(partial(fetch_lahore_daily_rain, weather_client), utc_now)
    app.state.site_soiling = SiteSoilingService(
        weather=RecentWeatherService(
            partial(fetch_lahore_recent_weather, weather_client, PAST_DAYS, FORECAST_DAYS), utc_now
        ),
        session_factory=app.state.read_session_factory,
        load_samples=app.state.site_samples.samples,
        valuation=Valuation(
            engine=lesco_engine,
            wash_cost_pkr=app.state.loss_calculator.wash_cost_pkr,
            station_export_override_pkr_per_kwh=station_profile.export_rate_override_pkr_per_kwh,
        ),
    )
    app.state.optimizer_pool = OptimizerPool(lesco_engine)
    # Pre-warm the dispatch problem for the station's hardware (every site is sized on first use).
    app.state.optimizer_pool.get(
        SiteSizes(
            pv_kwp=station_profile.pv_capacity_kw,
            battery_kwh=bess_config.capacity_kwh,
            reserve_pct=round(bess_config.min_soc_pct * 100),
        )
    )._get_dpp_bundle(24)
    logger_task = None
    if SETTINGS.inverter_poll_seconds > 0 and app.state.sems_cloud_reader is not None:
        logger_task = asyncio.create_task(
            run_inverter_logger(
                app.state.session_factory,
                SETTINGS.inverter_poll_seconds,
                cloud_reader=app.state.sems_cloud_reader,
            )
        )
    retrain_task = None
    if SETTINGS.ml_retrain_interval_hours > 0:
        retrain_task = asyncio.create_task(
            run_ml_retrain_scheduler(
                repo=repo,
                interval_hours=SETTINGS.ml_retrain_interval_hours,
                on_promoted=app.state.live_plan.invalidate_all,
            )
        )
    try:
        yield
    finally:
        if retrain_task is not None:
            retrain_task.cancel()
            with suppress(asyncio.CancelledError):
                await retrain_task
        if logger_task is not None:
            logger_task.cancel()
            with suppress(asyncio.CancelledError):
                await logger_task
        if app.state.sems_cloud_reader is not None:
            await app.state.sems_cloud_reader.close()
        await weather_client.aclose()
        app.state.engine.dispose()


def _email_sender() -> EmailSender:
    if SETTINGS.email_delivery == "console":
        return ConsoleEmailSender()
    return ResendEmailSender(SETTINGS.resend_api_key, SETTINGS.email_from)


def init_account_state(target: FastAPI) -> None:
    """Database, email, rate-limit and token-version state used by auth and the account routes."""
    engine = create_db_engine(SETTINGS.database_url)
    target.state.settings = SETTINGS
    target.state.engine = engine
    target.state.session_factory = create_session_factory(engine)
    target.state.read_session_factory = create_read_session_factory(engine)
    target.state.email_sender = _email_sender()
    target.state.rate_limiter = RateLimiter()
    target.state.token_versions = TokenVersionCache()
    if not hasattr(target.state, "sems_cloud_reader"):
        target.state.sems_cloud_reader = None


app = FastAPI(
    title="SolarSense EMS — High-Performance Compute API",
    description="REST & SSE Compute Gateway for Residential Hybrid Solar & Battery EMS (Station LHR-RES-01 / LESCO A-1 ToU)",
    version="1.0.0",
    lifespan=lifespan,
    # Default-deny: every route needs a valid bearer token unless its endpoint is marked @public.
    dependencies=[Depends(authenticate_request)],
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=list(SETTINGS.cors_origins),
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
    allow_headers=["Authorization", "Content-Type"],
)


@app.middleware("http")
async def security_headers(request: Request, call_next) -> Response:
    response: Response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault("Cache-Control", "no-store")
    return response


app.include_router(auth_router.router)
app.include_router(account_router.router)
app.include_router(alerts_router.router)
app.include_router(insights_router.router)
app.include_router(panels_router.router)


@app.get("/", tags=["Meta"])
@public
async def root():
    return {
        "service": "SolarSense EMS Compute API",
        "version": "1.0.0",
        "docs_url": "/docs",
        "openapi_url": "/openapi.json",
    }


@app.get("/health", response_model=HealthResponse, tags=["Health"])
@public
async def health_check():
    repo: EMSDataRepository = app.state.repo
    df = repo._df
    return HealthResponse(
        status="healthy",
        app_name="SolarSense EMS Compute Gateway",
        version="1.0.0",
        dataset_rows=df.height,
        date_range_start=str(df["timestamp"].min()),
        date_range_end=str(df["timestamp"].max()),
        solver_warmed_up=True,
    )


@app.get("/api/window", response_model=SimulationWindowResponse, tags=["Simulation"])
async def get_simulation_window(
    site: MySite,
    date: str = Query(..., description="Target date in YYYY-MM-DD format", examples=["2025-07-17"]),
    use_forecasts: bool = Query(default=False, description="True = ML forecasts; False = ground truth"),
):
    """
    Sub-5ms telemetry slice query.
    Extracts 24-hour simulation vectors from memory for direct client rendering.
    """
    if not site.is_station:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="station_only")
    repo: EMSDataRepository = app.state.repo
    try:
        dto = await run_in_threadpool(repo.get_simulation_window, date)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))

    solar_gen = list(dto.solar_generation_kw)
    factory_load = list(dto.factory_load_kw)

    if use_forecasts:
        try:
            sl = await run_in_threadpool(partial(repo.get_optimization_slice, date, use_forecasts=True))
            solar_gen = [float(x) for x in sl.solar_kw]
            factory_load = [float(x) for x in sl.factory_load_kw]
        except ValueError as e:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))

    net_power = [l - s for l, s in zip(factory_load, solar_gen)]

    return SimulationWindowResponse(
        date=dto.date_str,
        horizon_hours=dto.horizon_hours,
        timestamps=list(dto.timestamps),
        hours=list(dto.hours),
        solar_generation_kw=solar_gen,
        factory_load_kw=factory_load,
        net_power_kw=net_power,
        tariff_rates_pkr=list(dto.tariff_rates_pkr),
        tariff_windows=list(dto.tariff_windows),
        outage_flags=list(dto.outage_flags),
        baseline_electricity_cost_pkr=float(dto.baseline_electricity_cost_pkr),
        baseline_mdi_penalty_pkr=float(dto.baseline_mdi_penalty_pkr),
        total_baseline_cost_pkr=float(dto.total_baseline_cost_pkr),
        ghi_wm2=list(dto.ghi_wm2),
        temp_c=list(dto.temp_c),
    )


@app.post("/api/optimize", response_model=OptimizationResponse, tags=["Optimization"])
async def optimize_dispatch(request: OptimizationRequest, site: MySite):
    """
    Sub-25ms MILP Battery Dispatch Optimizer.
    Offloaded to worker threadpool to guarantee non-blocking asynchronous I/O.
    """
    if not site.is_station:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="station_only")
    repo: EMSDataRepository = app.state.repo
    optimizer: MILPBatteryOptimizer = app.state.optimizer

    # Optional dynamic tariff override policy (preserving residential sanctioned ceiling & export rate)
    policy = repo.policy
    if any(
        x is not None
        for x in (
            request.off_peak_rate_pkr,
            request.peak_rate_pkr,
            request.diesel_cost_pkr,
        )
    ):
        policy = TariffPolicy(
            off_peak_rate_pkr=(
                Decimal(str(request.off_peak_rate_pkr))
                if request.off_peak_rate_pkr is not None
                else repo.policy.off_peak_rate_pkr
            ),
            peak_rate_pkr=(
                Decimal(str(request.peak_rate_pkr))
                if request.peak_rate_pkr is not None
                else repo.policy.peak_rate_pkr
            ),
            diesel_cost_pkr=(
                Decimal(str(request.diesel_cost_pkr))
                if request.diesel_cost_pkr is not None
                else repo.policy.diesel_cost_pkr
            ),
            export_rate_pkr=repo.policy.export_rate_pkr,
            sanctioned_load_kw=repo.policy.sanctioned_load_kw,
            mdi_penalty_per_kw_pkr=repo.policy.mdi_penalty_per_kw_pkr,
        )

    try:
        slice_data = await run_in_threadpool(
            partial(
                repo.get_optimization_slice,
                origin_ts=request.date_str,
                policy=policy,
                use_forecasts=request.use_forecasts,
                override_initial_soc_kwh=request.initial_soc_kwh,
                override_mdi_high_water_kw=request.mdi_high_water_kw,
            )
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))

    # Execute CPU-bound MILP solve in worker threadpool
    result: DispatchResultDTO = await run_in_threadpool(optimizer.solve_24h_dispatch, slice_data)

    if result.baseline_total_pkr > Decimal("0.00"):
        savings_pct = float(result.net_savings_pkr / result.baseline_total_pkr) * 100.0
    else:
        savings_pct = 0.0

    # Net-metering export during grid-connected hours (anti-islanding: 0.0 kW during outages)
    p_export_list = [
        float(c) if int(o) == 0 else 0.0
        for c, o in zip(result.p_curtail_kw, slice_data.actual_outage_mask)
    ]
    export_rev_pkr = round(sum(p_export_list) * float(policy.export_rate_pkr), 2)

    return OptimizationResponse(
        window_start=result.window_start,
        status=result.status,
        solve_time_ms=result.solve_time_ms,
        timestamps=list(slice_data.timestamps_iso),
        solar_kw=[float(x) for x in slice_data.solar_kw],
        factory_load_kw=[float(x) for x in slice_data.factory_load_kw],
        p_grid_kw=[float(x) for x in result.p_grid_kw],
        p_export_kw=p_export_list,
        p_diesel_kw=[float(x) for x in result.p_diesel_kw],
        p_ch_kw=[float(x) for x in result.p_ch_kw],
        p_dis_kw=[float(x) for x in result.p_dis_kw],
        p_curtail_kw=[float(x) for x in result.p_curtail_kw],
        soc_kwh=[float(x) for x in result.soc_kwh],
        initial_soc_kwh=result.initial_soc_kwh,
        terminal_soc_kwh=result.terminal_soc_kwh,
        prior_mdi_high_water_kw=result.prior_mdi_high_water_kw,
        updated_mdi_high_water_kw=result.updated_mdi_high_water_kw,
        baseline_energy_pkr=float(result.baseline_energy_pkr),
        baseline_diesel_pkr=float(result.baseline_diesel_pkr),
        baseline_mdi_penalty_pkr=float(result.baseline_mdi_penalty_pkr),
        baseline_total_pkr=float(result.baseline_total_pkr),
        optimized_energy_pkr=float(result.optimized_energy_pkr),
        export_revenue_pkr=export_rev_pkr,
        optimized_diesel_pkr=float(result.optimized_diesel_pkr),
        optimized_mdi_penalty_pkr=float(result.optimized_mdi_penalty_pkr),
        degradation_cost_pkr=float(result.degradation_cost_pkr),
        optimized_total_pkr=float(result.optimized_total_pkr),
        net_savings_pkr=float(result.net_savings_pkr),
        savings_pct=round(savings_pct, 2),
        mdi_penalty_saved_pkr=float(result.mdi_penalty_saved_pkr),
        diesel_cost_saved_pkr=float(result.diesel_cost_saved_pkr),
    )


@app.get("/api/backtest/stream", tags=["Simulation"])
async def stream_backtest(
    site: MySite,
    start_date: str = Query("2025-07-01", description="Backtest start date (YYYY-MM-DD)"),
    days: int = Query(7, ge=1, le=498, description="Consecutive simulation days to step through"),
    use_forecasts: bool = Query(False, description="True = ML forecasts; False = ground truth"),
):
    """
    Server-Sent Events (SSE) Multi-Day Rolling Simulation Stream.
    Pushes stateful day-by-day optimization frames in real-time to Next.js clients.
    """
    if not site.is_station:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="station_only")
    repo: EMSDataRepository = app.state.repo
    optimizer: MILPBatteryOptimizer = app.state.optimizer

    async def event_generator() -> AsyncGenerator[str, None]:
        current_soc = None
        current_mdi_hw = None

        from datetime import datetime, timedelta
        from zoneinfo import ZoneInfo
        PKT = ZoneInfo("Asia/Karachi")

        try:
            curr_dt = datetime.strptime(start_date, "%Y-%m-%d").replace(tzinfo=PKT)
        except ValueError:
            yield f"event: error\ndata: {json.dumps({'error': 'Invalid start_date format'})}\n\n"
            return

        for day_idx in range(days):
            date_str = curr_dt.strftime("%Y-%m-%d")

            # Monthly peak demand ratchet reset on the 1st of each month to residential sanctioned ceiling (10.0 kW)
            if curr_dt.day == 1:
                current_mdi_hw = repo.policy.sanctioned_load_kw

            try:
                sl = await run_in_threadpool(
                    partial(
                        repo.get_optimization_slice,
                        origin_ts=date_str,
                        use_forecasts=use_forecasts,
                        override_initial_soc_kwh=current_soc,
                        override_mdi_high_water_kw=current_mdi_hw,
                    )
                )
            except ValueError as e:
                yield f"event: error\ndata: {json.dumps({'day': day_idx + 1, 'date': date_str, 'error': str(e)})}\n\n"
                break

            res = await run_in_threadpool(optimizer.solve_24h_dispatch, sl)

            # State continuity handover to next day
            current_soc = res.terminal_soc_kwh
            current_mdi_hw = res.updated_mdi_high_water_kw

            frame = {
                "day": day_idx + 1,
                "date": date_str,
                "status": res.status,
                "solve_time_ms": res.solve_time_ms,
                "baseline_total_pkr": float(res.baseline_total_pkr),
                "optimized_total_pkr": float(res.optimized_total_pkr),
                "net_savings_pkr": float(res.net_savings_pkr),
                "initial_soc_kwh": res.initial_soc_kwh,
                "terminal_soc_kwh": res.terminal_soc_kwh,
                "updated_mdi_high_water_kw": res.updated_mdi_high_water_kw,
            }

            yield f"event: frame\ndata: {json.dumps(frame)}\n\n"
            curr_dt += timedelta(days=1)
            await asyncio.sleep(0.01)  # Minimal yield to event loop

        yield f"event: complete\ndata: {json.dumps({'status': 'finished', 'total_days': days})}\n\n"

    return StreamingResponse(event_generator(), media_type="text/event-stream")


def _compute_soiling_status(
    app_state: Any,
    date_str: str,
    days_until_rain: int = 7,
) -> SoilingStatusResponse:
    """Computes O(1) daily soiling telemetry & econometric wash ROI for Station LHR-RES-01."""
    soiling_map: Dict[str, Dict[str, Any]] = app_state.soiling_map
    calc: SolarPlantLossCalculator = app_state.loss_calculator

    if date_str not in soiling_map:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Date '{date_str}' not found in calibrated soiling table (2025-07-01 to 2026-11-11).",
        )

    row = soiling_map[date_str]
    actual_gen = float(row.get("generation_kwh") or 0.0)

    if row.get("e_clean_kwh") is not None:
        expected_clean = float(row["e_clean_kwh"])
        pr = float(row.get("performance_ratio") or 1.0)
        derate_pct = float(row.get("soiling_derate_pct") or 0.0)
        loss_kwh = float(row.get("soiling_loss_kwh") or 0.0)
    else:
        model_pr = float(row.get("soiling_model_pr") or 0.85)
        pr = model_pr
        expected_clean = actual_gen / max(0.50, min(1.0, model_pr)) if actual_gen > 0 else 0.0
        loss_kwh = max(0.0, expected_clean - actual_gen)
        derate_pct = (loss_kwh / max(0.1, expected_clean)) * 100.0 if expected_clean > 0.1 else 0.0

    days_since_wash_raw = row.get("days_since_last_wash")
    if days_since_wash_raw is None:
        days_since_wash_raw = row.get("days_since_wash")
    days_since_wash = int(float(days_since_wash_raw)) if days_since_wash_raw is not None else None

    event_type = str(row.get("event_type") or "normal")

    # Dynamic valuation of lost soiling generation (blending avoided import cost vs export credit)
    profile: Optional[StationProfile] = getattr(app_state, "station_profile", None)
    engine: Optional[LescoCY2026TariffEngine] = getattr(app_state, "lesco_engine", None)
    tariff_override = None
    if profile is not None and engine is not None:
        try:
            df = app_state.repo._df
            exp_share = trailing_export_share(df, date_str, days=30)
            _, off_all_in = engine.get_all_in_tou_marginal_rates_pkr(
                include_electricity_duty=profile.include_electricity_duty,
                include_fpa_marginal=True,
            )
            exp_val = engine.marginal_value_of_exported_kwh(
                profile.regime,
                export_rate_override_pkr_per_kwh=profile.export_rate_override_pkr_per_kwh,
                include_electricity_duty=profile.include_electricity_duty,
            )
            blended_val = (1.0 - exp_share) * float(off_all_in) + exp_share * float(exp_val)
            tariff_override = round(blended_val, 2)
        except Exception:
            tariff_override = None

    roi = calc.evaluate_daily_cleaning_decision(
        daily_kwh_lost=loss_kwh,
        days_until_rain=days_until_rain,
        tariff_rate_override_pkr_per_kwh=tariff_override,
    )

    return SoilingStatusResponse(
        date=date_str,
        plant_capacity_kw=calc.plant_capacity_kw,
        total_panels=calc.num_panels,
        panel_rating_w=calc.panel_rating_w,
        actual_generation_kwh=round(actual_gen, 2),
        expected_clean_kwh=round(expected_clean, 2),
        performance_ratio=round(pr, 4),
        soiling_derate_pct=round(derate_pct, 2),
        daily_kwh_lost=roi["daily_kwh_lost"],
        daily_revenue_lost_pkr=roi["daily_revenue_lost_pkr"],
        days_since_last_wash=days_since_wash,
        event_type=event_type,
        days_until_next_rain=roi["days_until_next_rain"],
        projected_loss_before_rain_pkr=roi["projected_loss_before_rain_pkr"],
        wash_cost_pkr=roi["wash_cost_pkr"],
        net_cleaning_benefit_pkr=roi["net_cleaning_benefit_pkr"],
        decision=roi["decision"],
    )


_vision_fallback_lock = threading.Lock()


def _get_vision_monitor(app_state: Any):
    """Lazily initializes and caches the PyTorch EfficientNet-B2 CCTVPanelMonitor singleton."""
    if app_state.vision_monitor is None:
        lock = getattr(app_state, "vision_lock", None) or _vision_fallback_lock
        with lock:
            if app_state.vision_monitor is None:
                from src.vision.cctv_panel_monitor import CCTVPanelMonitor
                app_state.vision_monitor = CCTVPanelMonitor()
    return app_state.vision_monitor


@app.get("/api/dates", response_model=DateBoundsResponse, tags=["Meta"])
@public
async def get_available_dates():
    """
    Returns dataset calendar bounds and curated benchmark preset dates for the Next.js UI.
    """
    repo: EMSDataRepository = app.state.repo
    df = repo._df
    min_ts = str(df["timestamp"].min())[:10]
    max_ts = str(df["timestamp"].max())[:10]
    total_hours = df.height
    total_days = total_hours // 24

    presets = [
        PresetDateItem(
            date="2025-07-17",
            label="Peak Summer Monsoon & ToU Arbitrage",
            category="arbitrage",
            description="High solar yield (34.1 kWh) with evening Peak ToU (18:00-22:00 @ 46.85 PKR/kWh) battery discharge.",
        ),
        PresetDateItem(
            date="2026-07-01",
            label="Summer Feeder Outage & Islanding (4h Blackout)",
            category="blackout",
            description="4-hour LESCO grid blackout demonstrating zero-import anti-islanding and 5.12 kWh BESS backup.",
        ),
        PresetDateItem(
            date="2025-12-21",
            label="Winter Solstice Smog & Low-GHI Regime",
            category="winter",
            description="Lahore winter fog/smog low-irradiance regime with conservative 55% nocturnal blackout reserve.",
        ),
        PresetDateItem(
            date="2026-09-23",
            label="Confirmed Manual Panel Wash (PR Reset)",
            category="maintenance",
            description="Empirical manual wash event at Station 904-A JT resetting Performance Ratio to 1.0207.",
        ),
        PresetDateItem(
            date="2026-10-07",
            label="Post-Wash 14-Day Soiling Decay",
            category="soiling",
            description="14 days after the September 23 wash showing exponential dust accumulation (k = 1.211%/day).",
        ),
    ]

    return DateBoundsResponse(
        min_date=min_ts,
        max_date=max_ts,
        total_days=total_days,
        total_hours=total_hours,
        preset_dates=presets,
    )


@app.get("/api/soiling/status", response_model=SoilingStatusResponse, tags=["Soiling & Wash ROI"])
async def get_soiling_status(
    site: MySite,
    date: str = Query("2026-10-07", description="Target date in YYYY-MM-DD format", examples=["2026-10-07"]),
    days_until_rain: int = Query(7, ge=1, le=30, description="Forecasted dry days until next rainfall"),
):
    """
    Sub-1ms Soiling & Econometric Wash Advisor endpoint for Station LHR-RES-01 (7.02 kWp, 1,500 PKR wash cost).
    """
    if not site.is_station:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="station_only")
    return _compute_soiling_status(app.state, date_str=date, days_until_rain=days_until_rain)


@app.get("/api/vision/samples", response_model=VisionSamplesResponse, tags=["Computer Vision"])
async def get_vision_samples():
    """
    Lists curated holdout test panel images across all 5 defect classes for one-click UI inspection.
    """
    class_labels = {
        "clean": "Clean Bifacial Module (Nominal 0% Derate)",
        "dusty": "Uniform Particulate Soiling (~5% Optical Derate)",
        "bird_drop": "Localized Biological Shading (~12% Derate + Hot-Spot Risk)",
        "electrical_damage": "Bypass Diode / Junction Thermal Fault (~25% Derate)",
        "physical_damage": "Tempered Glass Fracture / Micro-Crack (~35% Derate)",
    }
    samples = []
    for cls_name, label_desc in class_labels.items():
        cls_dir = PANEL_TEST_DIR / cls_name
        if cls_dir.exists():
            imgs = sorted(cls_dir.glob("*.jpg"))[:2]
            for idx, img_path in enumerate(imgs, 1):
                rel_path = str(img_path.relative_to(PROJECT_ROOT))
                samples.append(
                    VisionSampleItem(
                        sample_id=f"{cls_name}_{idx:02d}",
                        ground_truth_class=cls_name,
                        sample_path=rel_path,
                        label=f"{label_desc} [#{idx}]",
                    )
                )

    return VisionSamplesResponse(
        total_samples=len(samples),
        classes=list(class_labels.keys()),
        samples=samples,
    )


# Clear-sky daily yield of the station's 7.02 kWp array in Lahore; a site's array yields in proportion.
STATION_CLEAR_SKY_KWH = 30.0


async def _dry_days(fallback: int) -> tuple[int, bool]:
    """Days until washing rain from the Lahore forecast (none in the horizon: the whole horizon), or `fallback`."""
    try:
        rain = await app.state.rain_forecast.forecast(utc_now().astimezone(PKT_TZ).date())
    except RainUnavailable:
        return fallback, False
    return (rain.horizon_days if rain.days_until_rain is None else rain.days_until_rain), True


def _lost_kwh_value(site: UserSite) -> float:
    """A lost kWh at the site's own tariff, blended by its recent logged export share (as the dust model does)."""
    now = utc_now()
    samples = app.state.site_samples.samples(site.site_id, now - timedelta(days=EXPORT_SHARE_DAYS + 1), now)
    recent = daily_energy(samples, before=now.astimezone(PKT_TZ).date())
    return lost_kwh_value_pkr(site, export_share(recent), app.state.site_soiling.valuation)


@app.post("/api/vision/inspect", response_model=VisionInspectResponse, tags=["Computer Vision"])
async def inspect_panel_image(request: VisionInspectRequest, site: MySite):
    """
    Executes EfficientNet-B2 5-class optical defect inspection (with 4-pass TTA) and couples the predicted
    optical derate with the signed-in user's array, tariff and the Lahore rain forecast.
    """
    from PIL import Image

    t0 = time.perf_counter()

    if request.base64_image:
        try:
            raw_b64 = request.base64_image.split(",")[-1]
            img_bytes = base64.b64decode(raw_b64)
            pil_img = Image.open(BytesIO(img_bytes)).convert("RGB")
        except Exception as e:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid base64_image payload: {e}",
            )
    elif request.sample_path:
        allowed_root = (PROJECT_ROOT / "data").resolve()
        candidate_path = (PROJECT_ROOT / request.sample_path).resolve()
        if not candidate_path.is_relative_to(allowed_root):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="sample_path must reside inside the repository data/ directory.",
            )
        if not candidate_path.is_file():
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Panel sample image not found: {request.sample_path}",
            )
        try:
            pil_img = Image.open(candidate_path).convert("RGB")
        except Exception as e:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Unable to open image file: {e}",
            )
    else:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Either sample_path or base64_image must be provided.",
        )

    smoother: StreamTemporalSmoother = getattr(app.state, "vision_smoother", None)
    if smoother is None:
        smoother = StreamTemporalSmoother(alpha=0.25, hysteresis_margin=0.06)
        app.state.vision_smoother = smoother

    if request.stream_id and request.reset_stream:
        smoother.reset(request.stream_id)

    excl_polys = STATION_904A_EXCLUSION_POLYGONS if (request.use_station_mask and site.is_station) else None
    panel_polys = STATION_904A_PANEL_POLYGONS if (request.use_station_mask and site.is_station) else None

    effective_roi = request.roi_box
    if effective_roi is None and request.use_station_mask and site.is_station:
        effective_roi = STATION_904A_LOCKED_ROI
    elif effective_roi is None and request.stream_id:
        effective_roi = smoother.get_locked_roi(request.stream_id)

    def _run_inference():
        monitor = _get_vision_monitor(app.state)
        return monitor.predict_pil_image(
            pil_img,
            use_tta=request.use_tta,
            auto_roi=request.auto_roi,
            roi_box=effective_roi,
            exclusion_polygons=excl_polys,
            panel_polygons=panel_polys,
        )

    try:
        diag = await run_in_threadpool(_run_inference)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))

    is_ood = bool(diag.get("is_ood", False))
    raw_probs = {k: float(v) for k, v in diag["all_probabilities"].items()}
    if request.stream_id:
        smoothed = smoother.update(
            request.stream_id,
            raw_probs,
            is_ood=is_ood,
            roi_box=diag.get("roi_box"),
            roi_applied=bool(diag.get("roi_applied", False)),
        )
        cond = smoothed.condition
        confidence = smoothed.confidence
        probs_out = smoothed.probabilities
        ema_frames = smoothed.frames_smoothed
    else:
        cond = str(diag["condition"])
        confidence = float(diag["confidence"])
        probs_out = raw_probs
        ema_frames = 1

    # Layer 3: Fetch electrical PR context gracefully (never fail vision endpoint on weather/DB timeout)
    pr_context = ElectricalPRContext(electrical_loss_pct=None, source="unavailable")
    soiling_svc: Optional[SiteSoilingService] = getattr(app.state, "site_soiling", None)
    if soiling_svc is not None and not is_ood:
        try:
            site_soil, _wx = await asyncio.wait_for(
                soiling_svc.soiling(site, utc_now()),
                timeout=1.5,
            )
            loss_pct = pr_loss_pct_from_curve(site_soil.model_pr)
            pr_context = ElectricalPRContext(
                electrical_loss_pct=loss_pct,
                daily_loss_kwh=site_soil.daily_loss_kwh,
                source="live" if site_soil.source == "live" else "recorded",
                days_since_clean=site_soil.logged_days_since_clean,
            )
        except (SoilingCollectingError, WeatherUnavailable, DatasetUnavailable, asyncio.TimeoutError):
            pr_context = ElectricalPRContext(electrical_loss_pct=None, source="unavailable")
        except Exception:
            pr_context = ElectricalPRContext(electrical_loss_pct=None, source="unavailable")

    calc: SolarPlantLossCalculator = app.state.loss_calculator
    nominal_clear_sky_kwh = STATION_CLEAR_SKY_KWH * site.sizes.pv_kwp / RESIDENTIAL_ARRAY_KWP
    dry_days, forecast_rain = await _dry_days(request.days_until_rain)
    dry_spell = f"{dry_days} dry days forecast" if forecast_rain else f"an assumed {dry_days} dry days (no rain forecast)"

    # Preliminary fusion to determine calibrated derate before ROI economics
    pre_fused = fuse_visual_and_electrical(
        cond,
        probs_out,
        is_ood=is_ood,
        pr_context=pr_context,
    )
    est_derate = 0.0 if is_ood else float(pre_fused.effective_derate_pr)
    est_daily_kwh_lost = round(nominal_clear_sky_kwh * est_derate, 2)
    roi = calc.evaluate_daily_cleaning_decision(
        daily_kwh_lost=est_daily_kwh_lost,
        days_until_rain=dry_days,
        tariff_rate_override_pkr_per_kwh=await run_in_threadpool(_lost_kwh_value, site),
    )
    fused = fuse_visual_and_electrical(
        cond,
        probs_out,
        is_ood=is_ood,
        pr_context=pr_context,
        projected_loss_pkr=roi["projected_loss_before_rain_pkr"],
        wash_cost_pkr=roi["wash_cost_pkr"],
        dry_spell_text=dry_spell,
    )

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return VisionInspectResponse(
        condition=cond,
        confidence=confidence,
        severity=fused.severity,
        requires_cleaning=fused.requires_cleaning,
        estimated_derate_pr=est_derate,
        all_probabilities=probs_out,
        estimated_daily_kwh_lost=est_daily_kwh_lost,
        estimated_daily_pkr_lost=roi["daily_revenue_lost_pkr"],
        projected_loss_before_rain_pkr=roi["projected_loss_before_rain_pkr"],
        wash_cost_pkr=roi["wash_cost_pkr"],
        recommended_action=fused.recommended_action,
        inference_time_ms=round(elapsed_ms, 2),
        is_ood=is_ood,
        ood_cosine=diag.get("ood_cosine"),
        entropy=float(diag.get("entropy", 0.0)),
        roi_applied=bool(diag.get("roi_applied", False)),
        soiling_tier=fused.soiling_tier,
        tier_label=fused.tier_label,
        fusion_mode=fused.fusion_mode,
        electrical_pr_loss_pct=fused.electrical_pr_loss_pct,
        ema_frames=ema_frames,
        mask_applied=bool(diag.get("mask_applied", False)),
    )


@app.post("/api/agent/advisory", response_model=AgentAdvisoryResponse, tags=["AI Agent Copilot"])
async def generate_agent_advisory(request: AgentAdvisoryRequest, site: MySite):
    """
    Synthesizes an executive natural-language briefing across 3 operational pillars:
    1. Grid & LESCO A-1 ToU Tariff Arbitrage (18:00-22:00 Peak @ 46.85 PKR/kWh)
    2. Blackout Resilience & 5.12 kWh LiFePO4 Reserve Management
    3. PV Soiling & Econometric Wash ROI (1,500 PKR threshold)
    """
    if not site.is_station:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="station_only")
    t0 = time.perf_counter()
    repo: EMSDataRepository = app.state.repo
    optimizer: MILPBatteryOptimizer = app.state.optimizer

    try:
        slice_data = await run_in_threadpool(
            partial(
                repo.get_optimization_slice,
                origin_ts=request.date_str,
                use_forecasts=request.use_forecasts,
            )
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))

    result: DispatchResultDTO = await run_in_threadpool(optimizer.solve_24h_dispatch, slice_data)

    # Check if date exists in soiling lookup; fallback to latest calibrated date if out of bounds
    soiling_date = request.date_str if request.date_str in app.state.soiling_map else "2026-10-07"
    soiling_status = _compute_soiling_status(
        app.state,
        date_str=soiling_date,
        days_until_rain=request.days_until_rain,
    )

    total_solar_kwh = float(sum(slice_data.solar_kw))
    total_load_kwh = float(sum(slice_data.factory_load_kw))
    total_grid_import_kwh = float(sum(result.p_grid_kw))
    outage_hours = int(sum(int(x) for x in slice_data.actual_outage_mask))
    max_outage_prob = float(max(slice_data.outage_prob))
    p_export_list = [
        float(c) if int(o) == 0 else 0.0
        for c, o in zip(result.p_curtail_kw, slice_data.actual_outage_mask)
    ]
    total_export_kwh = round(sum(p_export_list), 2)

    engine: Optional[LescoCY2026TariffEngine] = getattr(app.state, "lesco_engine", None)
    profile: Optional[StationProfile] = getattr(app.state, "station_profile", None)

    # Dynamic export valuation from station profile or regulatory regime
    if profile is not None and profile.export_rate_override_pkr_per_kwh is not None:
        export_rate = profile.export_rate_override_pkr_per_kwh
    elif engine is not None and profile is not None:
        export_rate = float(
            engine.config.nappp_grandfathered_rate_pkr_per_kwh
            if profile.regime == ProsumerRegime2026.GRANDFATHERED_NET_METERING
            else engine.config.naepp_export_rate_pkr_per_kwh
        )
    else:
        export_rate = float(repo.policy.export_rate_pkr)
    export_rev_pkr = round(total_export_kwh * export_rate, 2)

    # Seasonal Peak window metrics (PKT)
    if engine is not None:
        month = int(request.date_str[5:7])
        win = engine.get_seasonal_window(month)
        p_start, p_end = win.peak_start_hour, win.peak_end_hour
    else:
        p_start, p_end = 18, 22
    peak_window_str = f"{p_start:02d}:00–{p_end:02d}:00"
    peak_dis_kwh = float(sum(result.p_dis_kw[p_start:p_end]))
    peak_grid_kwh = float(sum(result.p_grid_kw[p_start:p_end]))

    headline = (
        f"Station LHR-RES-01 Executive Brief ({request.date_str}): "
        f"PKR {float(result.net_savings_pkr):,.1f} Net Dispatch Savings | "
        f"{outage_hours}h Grid Outage Isolated | Soiling Decision: {soiling_status.decision}"
    )

    dispatch_brief = (
        f"Across the 24-hour horizon on {request.date_str}, the 7.02 kWp bifacial array generated "
        f"{total_solar_kwh:.1f} kWh against a household demand of {total_load_kwh:.1f} kWh. "
        f"During the LESCO A-1 Peak ToU window ({peak_window_str} @ 46.85 PKR/kWh), the HiGHS MILP solver "
        f"discharged {peak_dis_kwh:.2f} kWh from the 5.12 kWh LiFePO4 pack while suppressing peak grid "
        f"recharging (peak import limited to {peak_grid_kwh:.2f} kWh). Surplus daytime generation exported "
        f"{total_export_kwh:.2f} kWh via net-metering (+PKR {export_rev_pkr:,.1f}), reducing total daily "
        f"operating cost from PKR {float(result.baseline_total_pkr):,.1f} to PKR {float(result.optimized_total_pkr):,.1f} "
        f"(net savings of PKR {float(result.net_savings_pkr):,.1f})."
    )

    if outage_hours > 0:
        blackout_brief = (
            f"Grid telemetry recorded {outage_hours} blackout hour(s) on {request.date_str} "
            f"(peak feeder outage risk P(outage) = {max_outage_prob * 100:.1f}%). Anti-islanding constraints "
            f"strictly enforced 0.00 kW grid import/export during de-energized hours, seamlessly transferring "
            f"household load to the GoodWe ES-Uniq inverter and 5.12 kWh battery above the 15% (0.768 kWh) emergency floor."
        )
    else:
        blackout_brief = (
            f"Zero feeder blackouts occurred on {request.date_str} (maximum forecasted outage probability "
            f"{max_outage_prob * 100:.1f}%). The optimizer maintained the 55% nocturnal blackout reserve "
            f"(2.816 kWh) during high-risk hours while cycling safely between {min(result.soc_kwh):.2f} kWh "
            f"and {max(result.soc_kwh):.2f} kWh."
        )

    defect_note = ""
    if request.defect_condition and request.defect_condition != "clean":
        defect_note = f" Optical CCTV inspection also flagged '{request.defect_condition}' on the array."

    soiling_brief = (
        f"Array Performance Ratio stands at {soiling_status.performance_ratio * 100:.1f}% "
        f"(soiling loss: {soiling_status.daily_kwh_lost:.2f} kWh/day = PKR {soiling_status.daily_revenue_lost_pkr:,.1f}/day). "
        f"Over the next {request.days_until_rain} dry days, cumulative dust loss is projected at "
        f"PKR {soiling_status.projected_loss_before_rain_pkr:,.1f} vs. the PKR {soiling_status.wash_cost_pkr:,.0f} "
        f"Lahore residential wash cost (net benefit: PKR {soiling_status.net_cleaning_benefit_pkr:,.1f}). "
        f"Recommendation: {soiling_status.decision}.{defect_note}"
    )

    actions = [
        f"Maintain GoodWe ES-Uniq ToU schedule: charge from solar 09:00–16:00, discharge {peak_dis_kwh:.2f} kWh across {peak_window_str} Peak window.",
        f"Enforce Post-Blackout Peak Recharge Suppression (cap grid import at household load during {peak_window_str} @ 46.85 PKR/kWh).",
        f"Soiling & Wash Action: {soiling_status.decision} (Projected {request.days_until_rain}-day loss: PKR {soiling_status.projected_loss_before_rain_pkr:,.0f} vs. PKR 1,500 wash).",
    ]
    if request.defect_condition in {"bird_drop", "electrical_damage", "physical_damage"}:
        actions.append(
            f"Priority Visual Alert: Inspect array for '{request.defect_condition}' flagged by EfficientNet-B2 CCTV monitor."
        )

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return AgentAdvisoryResponse(
        date=request.date_str,
        station_id="LHR-RES-01 / 904-A JT",
        headline=headline,
        dispatch_arbitrage_brief=dispatch_brief,
        blackout_resilience_brief=blackout_brief,
        soiling_maintenance_brief=soiling_brief,
        recommended_actions=actions,
        key_metrics={
            "solar_generation_kwh": round(total_solar_kwh, 2),
            "household_load_kwh": round(total_load_kwh, 2),
            "grid_import_kwh": round(total_grid_import_kwh, 2),
            "net_metering_export_kwh": total_export_kwh,
            "export_revenue_pkr": export_rev_pkr,
            "peak_battery_discharge_kwh": round(peak_dis_kwh, 2),
            "outage_hours": float(outage_hours),
            "net_savings_pkr": float(result.net_savings_pkr),
            "soiling_loss_kwh": soiling_status.daily_kwh_lost,
            "net_cleaning_benefit_pkr": soiling_status.net_cleaning_benefit_pkr,
        },
        generation_mode="deterministic_physics_synthesizer",
        latency_ms=round(elapsed_ms, 2),
    )


# =====================================================================
# CY 2026 LESCO v2 Endpoints (additive; legacy /api/optimize unchanged)
# =====================================================================

_PKR_LINE_FIELDS = (
    "peak_energy_charges_pkr", "off_peak_energy_charges_pkr", "variable_energy_charges_pkr",
    "fixed_charges_pkr", "qta_pkr", "fc_surcharge_pkr", "electricity_duty_current_pkr",
    "current_pre_gst_subtotal_pkr", "gst_on_current_bill_pkr", "fpa_base_pkr",
    "ed_and_gst_on_fpa_pkr", "ptv_fee_pkr", "subtotal_before_income_tax_pkr",
    "section_235_income_tax_pkr",
)


def _parse_regime(name: str) -> ProsumerRegime2026:
    try:
        return ProsumerRegime2026(name)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Unknown regime '{name}'. Use one of {[r.value for r in ProsumerRegime2026 if r != ProsumerRegime2026.NONE]}.",
        )


def _rate_str(value: float) -> str:
    return str(Decimal(repr(round(float(value), 2))).quantize(Decimal("0.01")))


def _dispatch_fields(timestamps, solar_kw, load_kw, outage_mask, res) -> Dict[str, Any]:
    """The Lesco2026OptimizeResponse fields for one solved 24h dispatch over the given inputs."""
    rates = res.import_rate_pkr_per_kwh
    peak = res.is_peak_mask > 0.5
    # Every month has a peak window; a flat (slab) tariff has the same rate in and out of it.
    peak_rate = float(rates[peak].max()) if peak.any() else float(rates.max())
    off_peak_rate = float(rates[~peak].min()) if (~peak).any() else float(rates.min())
    return dict(
        regime=res.regime.value,
        season=res.season,
        status=res.status,
        solve_time_ms=res.solve_time_ms,
        timestamps=list(timestamps),
        solar_kw=[float(x) for x in solar_kw],
        load_kw=[float(x) for x in load_kw],
        outage_flags=[int(x) for x in outage_mask],
        is_peak=[int(x) for x in res.is_peak_mask],
        p_grid_import_kw=res.p_grid_import_kw.tolist(),
        p_grid_export_kw=res.p_grid_export_kw.tolist(),
        p_ch_kw=res.p_ch_kw.tolist(),
        p_dis_kw=res.p_dis_kw.tolist(),
        p_curtail_kw=res.p_curtail_kw.tolist(),
        p_backup_kw=res.p_backup_kw.tolist(),
        soc_kwh=res.soc_kwh.tolist(),
        initial_soc_kwh=res.initial_soc_kwh,
        terminal_soc_kwh=res.terminal_soc_kwh,
        projected_month_to_date_import_kwh=res.projected_month_to_date_import_kwh,
        slab_ceiling_target_kwh=res.slab_ceiling_target_kwh,
        protected_200_guardrail_intact=res.protected_200_guardrail_intact,
        import_energy_cost_pkr=str(res.import_energy_cost_pkr),
        export_revenue_credit_pkr=str(res.export_revenue_credit_pkr),
        slab_cliff_penalty_pkr=str(res.slab_cliff_penalty_pkr),
        battery_wear_cost_pkr=str(res.battery_wear_cost_pkr),
        net_horizon_cost_pkr=str(res.net_horizon_cost_pkr),
        export_rate_used_pkr_per_kwh=str(res.export_rate_used_pkr_per_kwh),
        baseline_no_battery_cost_pkr=str(res.baseline_no_battery_cost_pkr),
        net_savings_pkr=str(res.net_savings_pkr),
        import_rate_pkr_per_kwh=rates.tolist(),
        peak_import_rate_pkr_per_kwh=_rate_str(peak_rate),
        off_peak_import_rate_pkr_per_kwh=_rate_str(off_peak_rate),
    )


@app.post("/api/v2/optimize", response_model=Lesco2026OptimizeResponse, tags=["LESCO 2026"])
async def optimize_dispatch_v2(request: Lesco2026OptimizeRequest, site: MySite):
    """
    24h battery dispatch under CY 2026 LESCO rules (seasonal peaks, regime-aware export value) for a day of the
    recorded station dataset, solved for the owner's saved battery, reserve and array. That data is the station
    owner's alone: 403 station_only for every other site (their plan is POST /api/v2/plan/today).
    """
    if not site.is_station:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="station_only")
    repo: EMSDataRepository = app.state.repo
    opt: Lesco2026BatteryDispatchOptimizer = app.state.optimizer_pool.get(site.sizes)
    regime = _parse_regime(request.regime)
    try:
        sl = await run_in_threadpool(
            partial(
                repo.get_optimization_slice,
                origin_ts=request.date_str,
                use_forecasts=request.use_forecasts,
            )
        )
        month = int(request.date_str[5:7])
    except (ValueError, IndexError) as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))

    mtd_import = request.prior_month_to_date_import_kwh
    netting_headroom = None
    profile: Optional[StationProfile] = getattr(app.state, "station_profile", None)
    if mtd_import <= 0.0:
        try:
            flows = compute_month_to_date_flows(repo._df, request.date_str, opt.tariff_engine)
            mtd_import = flows.import_kwh
            netting_headroom = flows.netting_headroom_kwh
        except Exception:
            mtd_import = 0.0

    export_rate_override = profile.export_rate_override_pkr_per_kwh if profile else None

    res = await run_in_threadpool(
        lambda: opt.optimize_24h(
            load_kw=sl.factory_load_kw,
            solar_kw=sl.solar_kw,
            month=month,
            regime=regime,
            outage_mask=sl.actual_outage_mask,
            initial_soc_kwh=request.initial_soc_kwh,
            prior_month_to_date_import_kwh=mtd_import,
            is_protected_consumer=request.is_protected_consumer,
            protected_guardrail_kwh=request.protected_guardrail_kwh,
            include_electricity_duty=request.include_electricity_duty,
            export_rate_override_pkr_per_kwh=export_rate_override,
            netting_headroom_kwh=netting_headroom,
        )
    )
    return Lesco2026OptimizeResponse(
        **_dispatch_fields(sl.timestamps_iso, sl.solar_kw, sl.factory_load_kw, sl.actual_outage_mask, res)
    )


async def _solve_plan_today(request: LivePlanRequest, site: UserSite) -> LivePlanResponse:
    """
    Today's live dispatch for `site`; shared by the plan and the daily brief. 503 weather_unavailable;
    409 collecting_data while a site other than the station has logged none of the recent history.
    """
    service: LivePlanService = app.state.live_plan
    regime = _parse_regime(request.regime)
    sizes = site.sizes
    try:
        inputs = await service.inputs(site)
    except WeatherUnavailable:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="weather_unavailable") from None
    except HistoryNotLogged:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="collecting_data") from None

    forecast = inputs.forecast
    battery = battery_for(sizes)
    opt: Lesco2026BatteryDispatchOptimizer = app.state.optimizer_pool.get(sizes)
    solar_kw = scale_solar(forecast.solar_kw, sizes.pv_kwp)
    start = inputs.initial_soc
    initial_soc_kwh = None if start is None else start.pct / 100.0 * battery.capacity_kwh
    # This month's metered imports and unused 1:1 netting, from the site's own log (a lower bound when it has
    # gaps). Without any logged hour this month the solver is told nothing rather than "zero so far".
    flows = inputs.month_flows
    profile: Optional[StationProfile] = getattr(app.state, "station_profile", None)
    # The station owner's contract export rate is theirs alone; every other site is valued by its regime.
    export_override = profile.export_rate_override_pkr_per_kwh if profile is not None and site.is_station else None
    res = await run_in_threadpool(
        lambda: opt.optimize_24h(
            load_kw=forecast.load_kw,
            solar_kw=solar_kw,
            month=forecast.day_start.month,
            regime=regime,
            outage_mask=inputs.outage_mask,
            initial_soc_kwh=initial_soc_kwh,
            prior_month_to_date_import_kwh=flows.import_kwh if flows else 0.0,
            is_protected_consumer=request.is_protected_consumer,
            include_electricity_duty=request.include_electricity_duty,
            export_rate_override_pkr_per_kwh=export_override,
            netting_headroom_kwh=flows.netting_headroom_kwh if flows else None,
        )
    )
    return LivePlanResponse(
        **_dispatch_fields(forecast.timestamps_iso, solar_kw, forecast.load_kw, inputs.outage_mask, res),
        date=forecast.day_start.date().isoformat(),
        outage_prob=[float(x) for x in forecast.outage_prob],
        history_logged_hours=forecast.history_logged_hours,
        history_hours=HISTORY_HOURS,
        pv_kwp=sizes.pv_kwp,
        battery_capacity_kwh=battery.capacity_kwh,
        reserve_floor_kwh=battery.min_soc_kwh,
        initial_soc_assumed=start is None,
        month_to_date_logged_days=flows.days_elapsed if flows else 0,
    )


@app.post("/api/v2/plan/today", response_model=LivePlanResponse, tags=["LESCO 2026"])
async def plan_today(request: LivePlanRequest, site: MySite):
    """
    Today's 24h dispatch (PKT) for the signed-in user's battery, reserve and array, solved on live
    forecasts: Open-Meteo weather for the day, and lag history from the logged inverter telemetry
    (recorded dataset where the log has gaps). Hours of today that already had a logged blackout are
    islanded; future hours are not assumed down. 404 before the user has set up a site.
    """
    return await _solve_plan_today(request, site)


@app.post("/api/agent/advisory/today", response_model=DailyBriefResponse, tags=["AI Agent Copilot"])
async def daily_brief_today(request: LivePlanRequest, site: MySite, now: Now) -> DailyBriefResponse:
    """
    Today's written brief for the signed-in user's site (src/api/daily_brief.py): today's live plan, the
    tariff engine's peak window and rates for the user's regime, the forecast outage risk and logged
    blackouts, the site's dust model and the rain forecast. A fixed template filled with computed figures.
    503 weather_unavailable when today's plan can't be made; 404 site_not_found before onboarding.
    """
    plan, dust, rain = await asyncio.gather(
        _solve_plan_today(request, site),
        site_dust(app.state.site_soiling, site, now),
        rain_outlook(app.state.rain_forecast, now.astimezone(PKT_TZ).date()),
    )
    tariff = tariff_facts(
        app.state.lesco_engine,
        _parse_regime(request.regime),
        date.fromisoformat(plan.date).month,
        request.include_electricity_duty,
    )
    return compose_brief(site, plan, tariff, dust, rain)


@app.post("/api/v2/bill/estimate", response_model=BillEstimateResponse, tags=["LESCO 2026"])
async def estimate_bill_v2(request: BillEstimateRequest):
    """Exact-paisa CY 2026 LESCO monthly bill (Decimal, ROUND_HALF_EVEN)."""
    engine: LescoCY2026TariffEngine = app.state.lesco_engine
    try:
        cat = ConsumerCategory2026(request.category)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Unknown category '{request.category}'.",
        )
    b = engine.calculate_monthly_bill(
        category=cat,
        sanctioned_load_kw=request.sanctioned_load_kw,
        current_kwh=request.current_kwh,
        peak_kwh=request.peak_kwh,
        off_peak_kwh=request.off_peak_kwh,
        fpa_reference_2m_prior_kwh=request.fpa_reference_2m_prior_kwh,
        include_electricity_duty=request.include_electricity_duty,
        is_atl_filer=request.is_atl_filer,
    )
    return BillEstimateResponse(
        category=b.category.value,
        slab_id=b.slab_id,
        current_total_kwh=str(b.current_total_kwh),
        line_items={f: str(getattr(b, f)) for f in _PKR_LINE_FIELDS},
        total_payable_pkr=str(b.total_payable_pkr),
        total_payable_rounded_rupee_pkr=str(b.total_payable_rounded_rupee_pkr),
        effective_all_in_rate_pkr_per_kwh=str(b.effective_all_in_rate_pkr_per_kwh),
    )


@app.get("/api/v2/tariff/peak-window", response_model=PeakWindowResponse, tags=["LESCO 2026"])
async def get_peak_window_v2(month: int = Query(..., ge=1, le=12)):
    """Seasonal ToU peak window for a calendar month."""
    engine: LescoCY2026TariffEngine = app.state.lesco_engine
    w = engine.get_seasonal_window(month)
    return PeakWindowResponse(
        month=month,
        season=w.season,
        peak_start_hour=w.peak_start_hour,
        peak_end_hour=w.peak_end_hour,
        peak_hours=list(range(w.peak_start_hour, w.peak_end_hour)),
    )


@app.post("/api/v2/prosumer/compare", response_model=ProsumerCompareResponse, tags=["LESCO 2026"])
async def compare_prosumer_v2(request: ProsumerCompareRequest):
    """Same month settled under grandfathered 1:1 netting vs. 2026 gross net-billing."""
    engine: LescoCY2026TariffEngine = app.state.lesco_engine

    def _settle(regime: ProsumerRegime2026):
        return engine.calculate_prosumer_settlement(
            regime=regime,
            sanctioned_load_kw=request.sanctioned_load_kw,
            gross_peak_import_kwh=request.gross_peak_import_kwh,
            gross_off_peak_import_kwh=request.gross_off_peak_import_kwh,
            gross_export_kwh=request.gross_export_kwh,
            fpa_reference_2m_prior_kwh=request.fpa_reference_2m_prior_kwh,
            include_electricity_duty=request.include_electricity_duty,
            is_atl_filer=request.is_atl_filer,
        )

    def _item(s) -> ProsumerSettlementItem:
        return ProsumerSettlementItem(
            regime=s.regime.value,
            net_billed_peak_import_kwh=str(s.net_billed_peak_import_kwh),
            net_billed_off_peak_import_kwh=str(s.net_billed_off_peak_import_kwh),
            net_surplus_export_kwh=str(s.net_surplus_export_kwh),
            export_credit_rate_pkr_per_kwh=str(s.export_credit_rate_pkr_per_kwh),
            gross_retail_import_bill_pkr=str(s.gross_retail_import_bill_pkr),
            export_credit_pkr=str(s.export_credit_pkr),
            net_payable_after_credits_pkr=str(s.net_payable_after_credits_pkr),
            closing_credit_carryforward_pkr=str(s.closing_credit_carryforward_pkr),
        )

    gf = _settle(ProsumerRegime2026.GRANDFATHERED_NET_METERING)
    nb = _settle(ProsumerRegime2026.NET_BILLING_2026)
    adv = (nb.net_payable_after_credits_pkr - gf.net_payable_after_credits_pkr) + (
        gf.closing_credit_carryforward_pkr - nb.closing_credit_carryforward_pkr
    )
    return ProsumerCompareResponse(
        grandfathered=_item(gf),
        net_billing_2026=_item(nb),
        grandfathered_advantage_pkr=str(adv),
    )


@app.get("/api/v2/inverter/live", response_model=InverterLiveResponse, tags=["Hardware Integration"])
async def get_inverter_live(site: MySite):
    """
    Live telemetry from the signed-in user's GoodWe SEMS+ cloud station.
    404 inverter_not_configured when SEMS+ cloud is not configured for this site's serial;
    503 when SEMS+ cloud cannot be reached.
    """
    try:
        t = await fetch_site_telemetry(
            serial=site.inverter_serial,
            cloud_reader=getattr(app.state, "sems_cloud_reader", None),
        )
        if t.meter_total_export_kwh is not None and t.meter_total_import_kwh is not None:
            local_day_start = datetime.fromisoformat(t.timestamp_iso).astimezone(PKT_TZ).replace(
                hour=0, minute=0, second=0, microsecond=0
            )
            baseline = await asyncio.to_thread(
                meter_day_baseline, app.state.read_session_factory, site.site_id, local_day_start
            )
            today_export_kwh, today_import_kwh = resolve_today_grid_energy(t, baseline)
        else:
            today_export_kwh, today_import_kwh = t.today_export_kwh, t.today_import_kwh
        return InverterLiveResponse(
            timestamp_iso=t.timestamp_iso,
            model_name=t.model_name,
            serial_number=t.serial_number,
            battery_soc_pct=t.battery_soc_pct,
            battery_soh_pct=t.battery_soh_pct,
            battery_voltage_v=t.battery_voltage_v,
            battery_current_a=t.battery_current_a,
            battery_power_w=t.battery_power_w,
            battery_mode=t.battery_mode,
            battery_temp_c=t.battery_temp_c,
            total_pv_power_w=t.total_pv_power_w,
            pv1_power_w=t.pv1_power_w,
            pv2_power_w=t.pv2_power_w,
            house_consumption_w=t.house_consumption_w,
            grid_voltage_v=t.grid_voltage_v,
            grid_frequency_hz=t.grid_frequency_hz,
            grid_active_power_w=t.grid_active_power_w,
            grid_mode=t.grid_mode,
            is_grid_connected=t.is_grid_connected,
            is_blackout=t.is_blackout,
            backup_voltage_v=t.backup_voltage_v,
            backup_power_w=t.backup_power_w,
            work_mode=t.work_mode,
            today_pv_kwh=t.today_pv_kwh,
            today_export_kwh=today_export_kwh,
            today_import_kwh=today_import_kwh,
            today_load_kwh=t.today_load_kwh,
            today_battery_charge_kwh=t.today_battery_charge_kwh,
            today_battery_discharge_kwh=t.today_battery_discharge_kwh,
            inverter_temp_air_c=t.inverter_temp_air_c,
            inverter_temp_radiator_c=t.inverter_temp_radiator_c,
        )
    except InverterNotConfiguredError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="inverter_not_configured")
    except InverterSerialMismatchError:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="inverter_serial_mismatch")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"Inverter offline or unreachable: {e}")


@app.get("/api/weather", response_model=LiveWeatherOut, tags=["Weather"])
async def get_live_weather(now: Now) -> LiveWeatherOut:
    """Live Lahore weather (Open-Meteo primary, cross-verified with GoodWe SEMS+ fallback)."""
    service: LiveWeatherService = app.state.weather_service
    try:
        return await service.get_weather(now)
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"weather_unavailable: {exc}",
        ) from None


@app.get("/api/ml/status", tags=["MLOps"])
def get_ml_status() -> Dict[str, Any]:
    """Returns loaded forecaster metadata, scheduler config, and latest retrain report summary."""
    repo: EMSDataRepository = app.state.repo
    solar_model, load_model, outage_model = repo.forecasters()
    return {
        "ml_retrain_interval_hours": SETTINGS.ml_retrain_interval_hours,
        "models": {
            "solar": solar_model.metadata,
            "load": load_model.metadata,
            "outage": outage_model.metadata,
        },
        "latest_retrain_report": load_latest_retrain_report(),
    }

