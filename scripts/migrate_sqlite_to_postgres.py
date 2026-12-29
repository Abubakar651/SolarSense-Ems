"""
Idempotent, type-safe SQLite -> PostgreSQL migration for SolarSense EMS.

Reads rows from a local SQLite database using SQLAlchemy Core table metadata
from `src.api.db.models` (never `sqlite3 .dump`), normalizes naive timestamps to
UTC-aware datetimes, preserves UUID/Decimal/bool/date/time types, and upserts
into PostgreSQL with `ON CONFLICT DO NOTHING` in strict foreign-key order.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import os
from pathlib import Path
import sys
from typing import Any

from dotenv import load_dotenv
from sqlalchemy import Table, create_engine, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import sessionmaker

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.api.db.models import (  # noqa: E402
    ActionToken,
    Alert,
    BlackoutWindow,
    InverterSample,
    NotificationPref,
    PanelWash,
    ReportPref,
    Site,
    UTCDateTime,
    User,
)

# Strict foreign-key parent-before-child ordering.
MIGRATION_ORDER: tuple[tuple[Table, int], ...] = (
    (User.__table__, 100),
    (ActionToken.__table__, 200),
    (Site.__table__, 100),
    (BlackoutWindow.__table__, 200),
    (NotificationPref.__table__, 200),
    (ReportPref.__table__, 200),
    (Alert.__table__, 200),
    (InverterSample.__table__, 500),
    (PanelWash.__table__, 200),
)


def _normalize_row(table: Table, row: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for col in table.columns:
        val = row[col.name]
        if val is not None and isinstance(col.type, UTCDateTime):
            if isinstance(val, str):
                parsed = datetime.fromisoformat(val)
                val = parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)
            elif isinstance(val, datetime):
                val = val.replace(tzinfo=timezone.utc) if val.tzinfo is None else val.astimezone(timezone.utc)
        out[col.name] = val
    return out


def migrate(source_url: str, target_url: str) -> dict[str, tuple[int, int, int]]:
    """
    Copies all tables from `source_url` to `target_url`.
    Returns `{table_name: (source_count, inserted_count, target_count)}`.
    """
    src_engine = create_engine(source_url)
    dst_engine = create_engine(
        target_url,
        connect_args={"prepare_threshold": None} if target_url.startswith("postgresql+psycopg") else {},
    )
    results: dict[str, tuple[int, int, int]] = {}
    try:
        with src_engine.connect() as src_conn, dst_engine.begin() as dst_conn:
            for table, batch_size in MIGRATION_ORDER:
                src_rows = src_conn.execute(select(table)).mappings().all()
                src_count = len(src_rows)
                inserted = 0
                if src_count:
                    normalized = [_normalize_row(table, dict(r)) for r in src_rows]
                    for idx in range(0, src_count, batch_size):
                        batch = normalized[idx : idx + batch_size]
                        stmt = pg_insert(table).values(batch).on_conflict_do_nothing()
                        res = dst_conn.execute(stmt)
                        if res.rowcount and res.rowcount > 0:
                            inserted += res.rowcount
                dst_count = dst_conn.execute(select(func.count()).select_from(table)).scalar_one()
                results[table.name] = (src_count, inserted, int(dst_count))
    finally:
        src_engine.dispose()
        dst_engine.dispose()
    return results


def main() -> int:
    load_dotenv(PROJECT_ROOT / ".env", override=False)
    parser = argparse.ArgumentParser(description="Migrate solarsense_local.db to PostgreSQL safely.")
    parser.add_argument(
        "--source",
        default=f"sqlite+pysqlite:///{PROJECT_ROOT / 'solarsense_local.db'}",
        help="Source SQLite SQLAlchemy URL.",
    )
    parser.add_argument(
        "--target",
        default=os.environ.get("DATABASE_URL", "").strip(),
        help="Target PostgreSQL SQLAlchemy URL (defaults to DATABASE_URL).",
    )
    args = parser.parse_args()
    if not args.target:
        raise RuntimeError("Target DATABASE_URL is empty.")
    if not args.target.startswith("postgresql"):
        raise RuntimeError("Target URL must be a PostgreSQL URL.")

    results = migrate(args.source, args.target)
    print(f"{'table':22s} {'source':>8s} {'inserted':>10s} {'target':>8s}")
    print("-" * 52)
    mismatches = 0
    for table_name, (src_c, ins_c, dst_c) in results.items():
        print(f"{table_name:22s} {src_c:8d} {ins_c:10d} {dst_c:8d}")
        if dst_c < src_c:
            mismatches += 1
    if mismatches:
        print(f"ERROR: {mismatches} table(s) have fewer rows in target than source.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
