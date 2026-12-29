"""
Idempotent GoodWe SEMS+ alarm & grid-loss fault backfill into `inverter_alarms`.

Paginates `GoodWeCloudReader.fetch_alarm_history()` (`/sems-alarm/api/alarm/page`)
and upserts normalized rows into PostgreSQL/SQLite keyed by `(site_id, warning_id)`.
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import date, datetime, time, timezone
from pathlib import Path
import sys

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.api.core.config import load_settings  # noqa: E402
from src.api.db.session import create_db_engine, create_session_factory  # noqa: E402
from src.api.telemetry_logger import connected_sites, store_alarms  # noqa: E402
from src.data_engineering.feature_store import PKT_TZ  # noqa: E402
from src.data_engineering.goodwe_cloud_reader import GoodWeCloudReader  # noqa: E402


async def run_backfill(*, since_date: date, max_pages: int, page_size: int) -> int:
    load_dotenv(PROJECT_ROOT / ".env", override=False)
    settings = load_settings()
    cloud_cfg = settings.sems_cloud_config()
    if cloud_cfg is None:
        raise RuntimeError("SEMS+ cloud credentials are missing in environment/.env.")

    since_utc = datetime.combine(since_date, time.min, tzinfo=PKT_TZ).astimezone(timezone.utc)
    engine = create_db_engine(settings.database_url)
    session_factory = create_session_factory(engine)
    reader = GoodWeCloudReader(cloud_cfg)
    try:
        sites = connected_sites(session_factory, cloud_serial=cloud_cfg.serial_number)
        if not sites:
            raise RuntimeError(f"No GoodWe site matching serial {cloud_cfg.serial_number} found in database.")

        alarms = await reader.fetch_alarm_history(
            since=since_utc,
            max_pages=max_pages,
            page_size=page_size,
        )
        for site_id, _serial in sites:
            store_alarms(session_factory, site_id, alarms)

        grid_losses = [a for a in alarms if a.is_grid_loss]
        active = [a for a in alarms if a.status == "Active"]
        if alarms:
            min_pkt = min(a.started_at for a in alarms).astimezone(PKT_TZ)
            max_pkt = max(a.started_at for a in alarms).astimezone(PKT_TZ)
            span = f"{min_pkt:%Y-%m-%d %H:%M} -> {max_pkt:%Y-%m-%d %H:%M} PKT"
        else:
            span = "none"
        print(
            f"Synced {len(alarms)} alarm(s) for {len(sites)} site(s) | "
            f"grid_loss={len(grid_losses)} | active={len(active)} | span={span}"
        )
        return 0
    finally:
        await reader.close()
        engine.dispose()


def main() -> int:
    parser = argparse.ArgumentParser(description="Backfill GoodWe SEMS+ alarm history into inverter_alarms.")
    parser.add_argument("--since", default="2026-10-25", help="Earliest PKT date (YYYY-MM-DD) to backfill.")
    parser.add_argument("--max-pages", type=int, default=15, help="Maximum alarm pages to fetch.")
    parser.add_argument("--page-size", type=int, default=100, help="Page size for /sems-alarm/api/alarm/page.")
    args = parser.parse_args()
    since_date = date.fromisoformat(args.since)
    return asyncio.run(run_backfill(since_date=since_date, max_pages=args.max_pages, page_size=args.page_size))


if __name__ == "__main__":
    raise SystemExit(main())
