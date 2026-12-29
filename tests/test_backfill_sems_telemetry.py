"""Unit tests for SEMS+ historical telemetry backfill (SS-3) and monthly stitching."""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
import uuid

from unittest.mock import patch

from scripts.backfill_sems_telemetry import parse_curve_to_samples, upsert_samples
from src.api.db.models import Base, Site, User
from src.api.db.session import create_db_engine, create_session_factory
from src.api.insights import DailyEnergyOut, EnergyHistoryOut, MonthlyMeterOut
from src.api.site_insights import energy_for_site
from src.api.site_sizing import SiteSizes
from src.api.telemetry_logger import load_samples
from src.api.user_site import UserSite
from src.forecast.live_forecast import TelemetrySample


def _curve_payload(points: dict[str, list[tuple[str, float | None]]]) -> dict:
    return {
        "dataList": [
            {"item": item, "powerData": [{"tp": tp, "power": val} for tp, val in pts]}
            for item, pts in points.items()
        ]
    }


def test_parse_curve_enforces_signs_night_zero_and_blackout_isolation():
    site_id = uuid.uuid4()
    curve = _curve_payload(
        {
            "pSystem": [
                ("2026-12-28 02:00:00", 0.5),   # Night leakage -> must be 0.0
                ("2026-12-28 12:00:00", 1.55246),
                ("2026-12-28 12:01:00", 1.6),   # Off 5-min cadence -> skipped
                ("2026-12-28 20:00:00", 0.2),   # Night -> must be 0.0
            ],
            "pConsum": [
                ("2026-12-28 02:00:00", 0.4),
                ("2026-12-28 12:00:00", 0.6053),
                ("2026-12-28 12:01:00", 0.6),
                ("2026-12-28 20:00:00", 0.30326),
            ],
            "pBat": [
                ("2026-12-28 02:00:00", 0.4),   # Discharging (+) -> stored negative
                ("2026-12-28 12:00:00", -0.83616),  # Charging (-) -> stored positive
                ("2026-12-28 20:00:00", 0.30326),
            ],
            "pGrid": [
                ("2026-12-28 02:00:00", -0.1),
                ("2026-12-28 12:00:00", 0.111),  # Exporting (+) -> stored positive
                ("2026-12-28 20:00:00", 0.5),    # Blackout -> must be 0.0
            ],
            "soc": [
                ("2026-12-28 02:00:00", 50),
                ("2026-12-28 12:00:00", 38),
                ("2026-12-28 20:00:00", 26),
            ],
            "gridConnStu": [
                ("2026-12-28 02:00:00", 1),
                ("2026-12-28 12:00:00", 1),
                ("2026-12-28 20:00:00", 0),      # Grid outage
            ],
        }
    )

    rows = parse_curve_to_samples(site_id, curve, interval_minutes=5)
    assert len(rows) == 3

    # 02:00 PKT -> zero nocturnal solar, discharge negative
    assert rows[0]["pv_power_w"] == 0.0
    assert rows[0]["battery_power_w"] == -400.0
    assert rows[0]["is_blackout"] is False

    # 12:00 PKT -> energy conservation: PV = Load + Charge + Export
    mid = rows[1]
    assert mid["pv_power_w"] == 1552.46
    assert mid["load_power_w"] == 605.3
    assert mid["battery_power_w"] == 836.16
    assert mid["grid_power_w"] == 111.0
    assert abs(mid["pv_power_w"] - (mid["load_power_w"] + mid["battery_power_w"] + mid["grid_power_w"])) < 0.05

    # 20:00 PKT -> zero nocturnal solar + blackout isolation
    out = rows[2]
    assert out["pv_power_w"] == 0.0
    assert out["is_blackout"] is True
    assert out["grid_power_w"] == 0.0
    assert out["battery_power_w"] == -303.26


def test_upsert_samples_is_idempotent():
    engine = create_db_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    factory = create_session_factory(engine)
    try:
        u1 = uuid.uuid4()
        with factory() as session:
            session.add(User(id=u1, email="bf@example.com", password_hash="x", name="BF"))
            site = Site(
                user_id=u1, name="BF", address="A", city="Lahore",
                pv_kwp=Decimal("7.02"), battery_kwh=Decimal("5.12"),
                inverter_make="GoodWe", inverter_serial="9010KESC253L0146",
                tariff_category="TOU_A1B", prosumer_regime="GRANDFATHERED_NET_METERING",
                sanctioned_load_kw=Decimal("10"),
            )
            session.add(site)
            session.commit()
            site_id = site.id

        rows = [
            {
                "site_id": site_id,
                "recorded_at": datetime(2026, 12, 28, 7, 0, tzinfo=timezone.utc),
                "pv_power_w": 1500.0,
                "load_power_w": 500.0,
                "grid_power_w": 200.0,
                "battery_power_w": 800.0,
                "battery_soc_pct": 40.0,
                "is_blackout": False,
                "meter_total_export_kwh": None,
                "meter_total_import_kwh": None,
            }
        ]
        upsert_samples(factory, rows)
        upsert_samples(factory, rows)
        loaded = load_samples(
            factory,
            site_id,
            datetime(2026, 12, 28, 0, 0, tzinfo=timezone.utc),
            datetime(2026, 12, 29, 0, 0, tzinfo=timezone.utc),
        )
        assert len(loaded) == 1
        assert loaded[0].pv_power_w == 1500.0
    finally:
        engine.dispose()


def test_energy_for_site_stitches_partial_november_from_recorded_and_logged():
    recorded = EnergyHistoryOut(
        daily=[
            DailyEnergyOut(date="2026-11-01", solar_kwh=10.0, load_kwh=12.0, import_kwh=5.0, export_kwh=3.0),
            DailyEnergyOut(date="2026-11-11", solar_kwh=11.0, load_kwh=13.0, import_kwh=6.0, export_kwh=4.0),
        ],
        monthly=[
            MonthlyMeterOut(month="2026-10", pv_kwh=500.0, load_kwh=800.0, purchased_kwh=400.0, sold_kwh=100.0),
        ],
        monthly_history=[
            MonthlyMeterOut(month="2026-10", pv_kwh=500.0, load_kwh=800.0, purchased_kwh=400.0, sold_kwh=100.0),
        ],
        metered_through="2026-11-11",
    )
    logged_days = [
        DailyEnergyOut(date="2026-11-12", solar_kwh=9.0, load_kwh=10.0, import_kwh=4.0, export_kwh=3.0),
        DailyEnergyOut(date="2026-12-01", solar_kwh=8.0, load_kwh=9.0, import_kwh=3.0, export_kwh=2.0),
    ]
    site = UserSite(
        site_id=uuid.uuid4(),
        is_station=True,
        inverter_host=None,
        updated_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
        sizes=SiteSizes(pv_kwp=7.02, battery_kwh=5.12, reserve_pct=15),
    )
    dummy_samples: list[TelemetrySample] = []

    with (
        patch("src.api.site_insights.insights.energy_history", return_value=recorded),
        patch("src.api.site_insights.daily_energy", return_value=logged_days),
    ):
        out = energy_for_site(site, dummy_samples, today=date(2026, 12, 2))

    assert out.metered_through == "2026-12-01"
    by_month = {m.month: m for m in out.monthly}
    assert list(by_month.keys()) == ["2026-10", "2026-11", "2026-12"]
    # Nov must include recorded Nov 1 + Nov 11 (10 + 11) PLUS logged Nov 12 (9) = 30.0
    assert by_month["2026-11"].pv_kwh == 30.0
    assert by_month["2026-12"].pv_kwh == 8.0
