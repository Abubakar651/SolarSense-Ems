"""
Idempotent GoodWe SEMS+ historical telemetry backfill into `inverter_samples`.

Fetches intraday curves from `GoodWeCloudReader.fetch_day_power_curve()`
(`statisticsAndPreV2`), resamples cleanly to `--interval-minutes` (default 5 min
= 12 samples/hour >= `MIN_SAMPLES_PER_HOUR`), enforces SolarSense physical laws
(zero nocturnal solar 20:00-04:59 PKT, anti-islanding blackout grid isolation,
and exact sign conventions), and upserts with `ON CONFLICT DO NOTHING`.
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import date, datetime, timedelta, timezone
import os
from pathlib import Path
import sys
from typing import Any
import uuid

from dotenv import load_dotenv
import httpx
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session, sessionmaker

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.api.core.config import load_settings  # noqa: E402
from src.api.db.models import InverterSample  # noqa: E402
from src.api.db.session import create_db_engine, create_session_factory  # noqa: E402
from src.api.telemetry_logger import connected_sites  # noqa: E402
from src.data_engineering.feature_store import PKT_TZ  # noqa: E402
from src.data_engineering.goodwe_cloud_reader import GoodWeCloudReader  # noqa: E402

POWER_ITEMS = ("pSystem", "pConsum", "pBat", "pGrid", "soc", "gridConnStu")


def _parse_pkt_tp(tp: str) -> datetime:
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(tp.strip(), fmt).replace(tzinfo=PKT_TZ)
        except ValueError:
            continue
    raise ValueError(f"Unrecognized SEMS+ timestamp: {tp!r}")


def _to_float_or_none(val: Any) -> float | None:
    if val is None:
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def parse_curve_to_samples(
    site_id: uuid.UUID,
    curve_data: dict[str, Any],
    *,
    interval_minutes: int = 5,
    cutoff_utc: datetime | None = None,
) -> list[dict[str, Any]]:
    """
    Converts a SEMS+ `statisticsAndPreV2` response dict into `inverter_samples` row dicts.

    Sign & physics conventions (matching `GoodWeCloudReader` / `InverterSample`):
    - Timestamps are parsed in `Asia/Karachi` (`UTC+05:00`) and converted to UTC-aware datetimes.
    - Solar (`pv_power_w`): strictly 0.0 during local hours 20:00..04:59 PKT; clamped >= 0.0.
    - Battery (`battery_power_w`): SEMS+ `pBat` is `-` charging / `+` discharging, inverted so
      stored `battery_power_w` is `+` charging / `-` discharging.
    - Blackout (`is_blackout`): `gridConnStu == 0.0`.
    - Grid (`grid_power_w`): strictly 0.0 during blackouts; otherwise `pGrid * 1000.0` (`+` export,
      `-` import).
    """
    if interval_minutes <= 0:
        raise ValueError("interval_minutes must be positive")

    buckets: dict[str, dict[str, float]] = {}
    for series in curve_data.get("dataList") or []:
        item = str(series.get("item") or "")
        if item not in POWER_ITEMS:
            continue
        for pt in series.get("powerData") or []:
            tp = pt.get("tp")
            if not isinstance(tp, str) or not tp.strip():
                continue
            val = _to_float_or_none(pt.get("power"))
            if val is None:
                continue
            buckets.setdefault(tp.strip(), {})[item] = val

    rows: list[dict[str, Any]] = []
    for tp_str in sorted(buckets.keys()):
        point = buckets[tp_str]
        if not any(k in point for k in ("pSystem", "pConsum", "pBat", "pGrid", "soc")):
            continue
        pkt_dt = _parse_pkt_tp(tp_str)
        if pkt_dt.minute % interval_minutes != 0 or pkt_dt.second != 0:
            continue
        utc_dt = pkt_dt.astimezone(timezone.utc)
        if cutoff_utc is not None and utc_dt > cutoff_utc:
            continue

        pv_w = round(max(0.0, point.get("pSystem", 0.0) * 1000.0), 2)
        if pkt_dt.hour >= 20 or pkt_dt.hour < 5:
            pv_w = 0.0

        load_w = round(max(0.0, point.get("pConsum", 0.0) * 1000.0), 2)
        bat_w = round(-point.get("pBat", 0.0) * 1000.0, 2) + 0.0
        grid_conn = point.get("gridConnStu")
        is_blackout = grid_conn is not None and grid_conn == 0.0
        grid_w = 0.0 if is_blackout else round(point.get("pGrid", 0.0) * 1000.0, 2) + 0.0
        soc_pct = round(max(0.0, min(100.0, point.get("soc", 0.0))), 1)

        rows.append(
            {
                "site_id": site_id,
                "recorded_at": utc_dt,
                "pv_power_w": pv_w,
                "load_power_w": load_w,
                "grid_power_w": grid_w,
                "battery_power_w": bat_w,
                "battery_soc_pct": soc_pct,
                "is_blackout": is_blackout,
                "meter_total_export_kwh": None,
                "meter_total_import_kwh": None,
            }
        )
    return rows


def upsert_samples(
    session_factory: sessionmaker[Session],
    rows: list[dict[str, Any]],
    *,
    batch_size: int = 500,
) -> int:
    """Idempotently inserts sample dicts with `ON CONFLICT DO NOTHING`. Returns count attempted."""
    if not rows:
        return 0
    with session_factory() as session:
        insert = pg_insert if session.get_bind().dialect.name == "postgresql" else sqlite_insert
        for idx in range(0, len(rows), batch_size):
            batch = rows[idx : idx + batch_size]
            session.execute(insert(InverterSample).values(batch).on_conflict_do_nothing())
        session.commit()
    return len(rows)


def _iter_dates(start: date, end: date) -> list[date]:
    days: list[date] = []
    cur = start
    while cur <= end:
        days.append(cur)
        cur += timedelta(days=1)
    return days


async def backfill_range(
    reader: GoodWeCloudReader,
    session_factory: sessionmaker[Session],
    site_id: uuid.UUID,
    start_date: date,
    end_date: date,
    *,
    interval_minutes: int = 5,
    dry_run: bool = False,
    verify_production: bool = False,
    pause_seconds: float = 1.5,
    max_retries: int = 4,
) -> tuple[int, list[str]]:
    cutoff_utc = datetime.now(timezone.utc)
    total_rows = 0
    empty_days: list[str] = []

    for day in _iter_dates(start_date, end_date):
        day_str = day.isoformat()
        curve: dict[str, Any] = {}
        for attempt in range(max_retries + 1):
            try:
                curve = await reader.fetch_day_power_curve(day_str)
                break
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code != 429 or attempt >= max_retries:
                    raise
                retry_after = exc.response.headers.get("retry-after")
                wait_s = float(retry_after) if retry_after and retry_after.isdigit() else 10.0 * (2**attempt)
                print(f"  {day_str}: HTTP 429 rate limited, sleeping {wait_s:.0f}s (retry {attempt + 1}/{max_retries})")
                await asyncio.sleep(wait_s)
        rows = parse_curve_to_samples(
            site_id,
            curve,
            interval_minutes=interval_minutes,
            cutoff_utc=cutoff_utc,
        )
        if not rows:
            empty_days.append(day_str)
            print(f"  {day_str}: 0 samples (empty)")
            continue
        if not dry_run:
            upsert_samples(session_factory, rows)
        total_rows += len(rows)
        extra = ""
        if verify_production:
            prod = await reader.fetch_daily_production(day_str)
            pv_kwh = prod.get("proSystemTotalStats")
            if pv_kwh is not None:
                extra = f" | cloud_pv_kwh={pv_kwh}"
        print(f"  {day_str}: {len(rows):3d} samples {'(dry-run)' if dry_run else 'upserted'}{extra}")
        if pause_seconds > 0:
            await asyncio.sleep(pause_seconds)

    return total_rows, empty_days


def main() -> int:
    load_dotenv(PROJECT_ROOT / ".env", override=False)
    parser = argparse.ArgumentParser(description="Backfill SEMS+ intraday curves into inverter_samples.")
    parser.add_argument("--start-date", default="2026-11-12", help="Inclusive start date (YYYY-MM-DD, PKT).")
    parser.add_argument(
        "--end-date",
        default=datetime.now(PKT_TZ).date().isoformat(),
        help="Inclusive end date (YYYY-MM-DD, PKT).",
    )
    parser.add_argument("--interval-minutes", type=int, default=5, help="Downsampling cadence in minutes.")
    parser.add_argument("--dry-run", action="store_true", help="Parse and print counts without writing.")
    parser.add_argument("--verify-production", action="store_true", help="Cross-check daily PV kWh summary.")
    parser.add_argument("--pause", type=float, default=1.5, help="Delay between daily API requests in seconds.")
    args = parser.parse_args()

    start_date = date.fromisoformat(args.start_date)
    end_date = date.fromisoformat(args.end_date)
    if start_date > end_date:
        raise ValueError("--start-date must be <= --end-date")

    settings = load_settings(os.environ)
    cloud_cfg = settings.sems_cloud_config()
    if cloud_cfg is None:
        raise RuntimeError("SEMS+ cloud credentials are not configured in .env.")

    engine = create_db_engine(settings.database_url)
    factory = create_session_factory(engine)
    try:
        sites = connected_sites(factory, cloud_serial=cloud_cfg.serial_number)
        if not sites:
            raise RuntimeError(f"No GoodWe site matching serial {cloud_cfg.serial_number} found in database.")
        site_id, serial = sites[0]
        print(f"Backfilling site={site_id} serial={serial} range={start_date}..{end_date} interval={args.interval_minutes}m")

        async def _run() -> tuple[int, list[str]]:
            reader = GoodWeCloudReader(cloud_cfg)
            try:
                return await backfill_range(
                    reader,
                    factory,
                    site_id,
                    start_date,
                    end_date,
                    interval_minutes=args.interval_minutes,
                    dry_run=args.dry_run,
                    verify_production=args.verify_production,
                    pause_seconds=args.pause,
                )
            finally:
                await reader.close()

        total, empty_days = asyncio.run(_run())
        print(f"Done: {total} sample rows processed across {len(_iter_dates(start_date, end_date))} day(s).")
        if empty_days:
            print(f"Empty days ({len(empty_days)}): {', '.join(empty_days)}")
        return 0
    finally:
        engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
