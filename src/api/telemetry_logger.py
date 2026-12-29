"""
Background logger that records every connected site's GoodWe SEMS+ cloud telemetry every few minutes
(`inverter_samples`).

Each site matching the configured SEMS+ cloud station serial is polled over HTTPS and its samples are
stored under its own site id. The logger outlives transient network/API errors: a failure is logged
once when it starts and once when it clears (per site), and polling carries on.
"""

from __future__ import annotations

import asyncio
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
import logging
import threading
from typing import ContextManager
import uuid

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session, sessionmaker

from src.api.db.models import InverterSample, Site
from src.data_engineering.goodwe_cloud_reader import GoodWeCloudReader
from src.data_engineering.goodwe_live_reader import GoodWeLiveTelemetryDTO
from src.forecast.live_forecast import TelemetrySample

log = logging.getLogger(__name__)

# Sites are polled concurrently, but their writes go one at a time on SQLite (tests, local runs), which
# can share a single connection where concurrent use fails ("bad parameter or other API misuse").
# PostgreSQL uses its own connection pool and skips this process-wide lock.
_store_lock = threading.Lock()


def _session_lock(session_factory: sessionmaker[Session]) -> ContextManager[object]:
    bind = session_factory.kw.get("bind")
    dialect_name = bind.dialect.name if bind is not None else ""
    return _store_lock if dialect_name == "sqlite" else nullcontext()


def sample_from_telemetry(site_id: uuid.UUID, telemetry: GoodWeLiveTelemetryDTO) -> InverterSample:
    return InverterSample(
        site_id=site_id,
        recorded_at=datetime.fromisoformat(telemetry.timestamp_iso),
        pv_power_w=max(0.0, telemetry.total_pv_power_w),
        load_power_w=max(0.0, telemetry.house_consumption_w),
        grid_power_w=telemetry.grid_active_power_w,
        battery_power_w=telemetry.battery_power_w,
        battery_soc_pct=telemetry.battery_soc_pct,
        is_blackout=telemetry.is_blackout,
        meter_total_export_kwh=telemetry.meter_total_export_kwh,
        meter_total_import_kwh=telemetry.meter_total_import_kwh,
    )


def store_sample(session_factory: sessionmaker[Session], sample: InverterSample) -> None:
    """Stores one sample; a reading with the same site and timestamp as a stored one is skipped."""
    values = {c.key: getattr(sample, c.key) for c in InverterSample.__table__.columns}
    with _session_lock(session_factory), session_factory() as session:
        insert = pg_insert if session.get_bind().dialect.name == "postgresql" else sqlite_insert
        session.execute(insert(InverterSample).values(values).on_conflict_do_nothing())
        session.commit()


def serial_matches(telemetry: GoodWeLiveTelemetryDTO, site_serial: str) -> bool:
    """Whether a cloud reading belongs to the site's registered inverter serial."""
    return telemetry.serial_number.strip().upper() == site_serial.strip().upper()


class InverterNotConfiguredError(RuntimeError):
    """Raised when SEMS+ cloud telemetry is not configured for the site's serial."""


class InverterSerialMismatchError(ValueError):
    """Raised when the returned cloud telemetry serial does not match the site's serial."""


def _cloud_matches_site(cloud_reader: GoodWeCloudReader | None, serial: str) -> bool:
    return (
        cloud_reader is not None
        and bool(serial.strip())
        and serial.strip().upper() == cloud_reader.config.serial_number.strip().upper()
    )


async def fetch_site_telemetry(
    *,
    serial: str,
    cloud_reader: GoodWeCloudReader | None,
) -> GoodWeLiveTelemetryDTO:
    """
    Fetches live telemetry for one site from GoodWe SEMS+ cloud.

    Tenant isolation: cloud telemetry is only served when `site.inverter_serial` matches the
    configured cloud station's serial number.
    """
    if cloud_reader is None or not _cloud_matches_site(cloud_reader, serial):
        raise InverterNotConfiguredError("inverter_not_configured")

    telemetry = await cloud_reader.fetch_telemetry()
    if not serial_matches(telemetry, serial):
        raise InverterSerialMismatchError("inverter_serial_mismatch")
    return telemetry


def connected_sites(
    session_factory: sessionmaker[Session],
    *,
    cloud_serial: str | None = None,
) -> list[tuple[uuid.UUID, str]]:
    """(site id, inverter serial) for every GoodWe site matching the configured cloud station."""
    if not cloud_serial or not cloud_serial.strip():
        return []

    with _session_lock(session_factory), session_factory() as session:
        rows = session.execute(
            select(Site.id, Site.inverter_serial).where(
                Site.inverter_make == "GoodWe",
                func.upper(Site.inverter_serial) == cloud_serial.strip().upper(),
            )
        ).all()
    return [(site_id, serial) for site_id, serial in rows]


def meter_day_baseline(
    session_factory: sessionmaker[Session],
    site_id: uuid.UUID,
    local_day_start: datetime,
) -> tuple[float, float] | None:
    """
    Returns (meter_total_export_kwh, meter_total_import_kwh) at the start of the local day.

    Uses the latest reading from the prior 24 hours up to local midnight; if none exists, accepts
    the earliest sample within 15 minutes after midnight so mid-day startups do not reset daily totals.
    """
    day_utc = local_day_start.astimezone(timezone.utc)
    prior_start = day_utc - timedelta(hours=24)
    grace_end = day_utc + timedelta(minutes=15)
    with _session_lock(session_factory), session_factory() as session:
        prior = session.execute(
            select(InverterSample.meter_total_export_kwh, InverterSample.meter_total_import_kwh)
            .where(
                InverterSample.site_id == site_id,
                InverterSample.meter_total_export_kwh.is_not(None),
                InverterSample.meter_total_import_kwh.is_not(None),
                InverterSample.recorded_at >= prior_start,
                InverterSample.recorded_at <= day_utc,
            )
            .order_by(InverterSample.recorded_at.desc())
            .limit(1)
        ).first()
        if prior is not None:
            return (float(prior.meter_total_export_kwh), float(prior.meter_total_import_kwh))

        early = session.execute(
            select(InverterSample.meter_total_export_kwh, InverterSample.meter_total_import_kwh)
            .where(
                InverterSample.site_id == site_id,
                InverterSample.meter_total_export_kwh.is_not(None),
                InverterSample.meter_total_import_kwh.is_not(None),
                InverterSample.recorded_at > day_utc,
                InverterSample.recorded_at <= grace_end,
            )
            .order_by(InverterSample.recorded_at.asc())
            .limit(1)
        ).first()
        if early is not None:
            return (float(early.meter_total_export_kwh), float(early.meter_total_import_kwh))
    return None


def resolve_today_grid_energy(
    telemetry: GoodWeLiveTelemetryDTO,
    baseline: tuple[float, float] | None,
) -> tuple[float, float]:
    """
    Resolves today's (export_kwh, import_kwh) using smart-meter midnight deltas when available,
    falling back to inverter AC-port daily registers before the first midnight baseline is recorded.
    """
    if (
        baseline is not None
        and telemetry.meter_total_export_kwh is not None
        and telemetry.meter_total_import_kwh is not None
        and telemetry.meter_total_export_kwh >= baseline[0]
        and telemetry.meter_total_import_kwh >= baseline[1]
    ):
        return (
            round(telemetry.meter_total_export_kwh - baseline[0], 2),
            round(telemetry.meter_total_import_kwh - baseline[1], 2),
        )
    return (telemetry.today_export_kwh, telemetry.today_import_kwh)


def load_samples(
    session_factory: sessionmaker[Session], site_id: uuid.UUID, start: datetime, end: datetime
) -> list[TelemetrySample]:
    """One site's samples with start <= recorded_at <= end, oldest first."""
    with _session_lock(session_factory), session_factory() as session:
        rows = session.scalars(
            select(InverterSample)
            .where(
                InverterSample.site_id == site_id,
                InverterSample.recorded_at >= start,
                InverterSample.recorded_at <= end,
            )
            .order_by(InverterSample.recorded_at)
        ).all()
    return [
        TelemetrySample(
            recorded_at=r.recorded_at,
            pv_power_w=r.pv_power_w,
            load_power_w=r.load_power_w,
            battery_soc_pct=r.battery_soc_pct,
            is_blackout=r.is_blackout,
            grid_power_w=r.grid_power_w,
            battery_power_w=r.battery_power_w,
        )
        for r in rows
    ]


async def poll_site(
    session_factory: sessionmaker[Session],
    site_id: uuid.UUID,
    serial: str,
    *,
    cloud_reader: GoodWeCloudReader,
) -> None:
    """
    Reads one site's SEMS+ cloud telemetry and stores the sample. Raises whatever the read or
    the write raised, and ValueError (storing nothing) when the returned serial mismatches.
    """
    telemetry = await fetch_site_telemetry(serial=serial, cloud_reader=cloud_reader)
    sample = sample_from_telemetry(site_id, telemetry)
    await asyncio.to_thread(store_sample, session_factory, sample)


async def run_inverter_logger(
    session_factory: sessionmaker[Session],
    interval_seconds: float,
    *,
    cloud_reader: GoodWeCloudReader | None,
) -> None:
    """Polls every cloud-matched GoodWe site until cancelled (the API lifespan cancels it on shutdown)."""
    if cloud_reader is None:
        return
    failing: set[uuid.UUID] = set()
    cloud_serial = cloud_reader.config.serial_number
    while True:
        try:
            sites = await asyncio.to_thread(connected_sites, session_factory, cloud_serial=cloud_serial)
        except Exception:
            log.warning("Could not list sites to poll; retrying in %.0f s", interval_seconds, exc_info=True)
            sites = []
        results = await asyncio.gather(
            *(
                poll_site(session_factory, site_id, serial, cloud_reader=cloud_reader)
                for site_id, serial in sites
            ),
            return_exceptions=True,
        )
        for (site_id, _serial), result in zip(sites, results):
            if isinstance(result, asyncio.CancelledError):
                raise result
            if isinstance(result, BaseException):
                if site_id not in failing:
                    log.warning("Telemetry logging failed for site %s", site_id, exc_info=result)
                failing.add(site_id)
            elif site_id in failing:
                log.info("Telemetry logging recovered for site %s", site_id)
                failing.discard(site_id)
        await asyncio.sleep(interval_seconds)
