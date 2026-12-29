"""Unit tests for cloud-only GoodWe telemetry logger, site matching, and idempotent sample storage."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import uuid

import pytest

from src.api.db.models import Base, Site, User
from src.api.db.session import create_db_engine, create_session_factory
from src.api.telemetry_logger import (
    InverterNotConfiguredError,
    InverterSerialMismatchError,
    connected_sites,
    fetch_site_telemetry,
    load_samples,
    meter_day_baseline,
    poll_site,
    resolve_today_grid_energy,
    sample_from_telemetry,
    store_sample,
)
from src.data_engineering.feature_store import PKT_TZ
from src.data_engineering.goodwe_cloud_reader import SEMSCloudConfig
from src.data_engineering.goodwe_live_reader import GoodWeLiveTelemetryDTO


def _make_dto(
    ts: str,
    *,
    serial: str = "9010KESC253L0146",
    meter_exp: float | None = None,
    meter_imp: float | None = None,
) -> GoodWeLiveTelemetryDTO:
    return GoodWeLiveTelemetryDTO(
        timestamp_iso=ts,
        model_name="GW10K-ES-C10",
        serial_number=serial,
        battery_soc_pct=70.0,
        battery_soh_pct=100.0,
        battery_voltage_v=52.0,
        battery_current_a=-10.0,
        battery_power_w=-520.0,
        battery_mode="Discharge",
        battery_temp_c=28.0,
        pv1_voltage_v=300.0,
        pv1_power_w=1000.0,
        pv2_voltage_v=300.0,
        pv2_power_w=1000.0,
        total_pv_power_w=2000.0,
        grid_voltage_v=230.0,
        grid_frequency_hz=50.0,
        grid_active_power_w=500.0,
        grid_mode="Connected",
        is_grid_connected=True,
        is_blackout=False,
        house_consumption_w=1500.0,
        backup_voltage_v=230.0,
        backup_power_w=100.0,
        work_mode="Normal (On-Grid)",
        today_pv_kwh=10.0,
        today_export_kwh=4.0,
        today_import_kwh=1.0,
        today_load_kwh=7.0,
        today_battery_charge_kwh=2.0,
        today_battery_discharge_kwh=1.0,
        inverter_temp_air_c=35.0,
        inverter_temp_radiator_c=40.0,
        meter_total_export_kwh=meter_exp,
        meter_total_import_kwh=meter_imp,
    )


class _FakeCloudReader:
    def __init__(self, serial: str, dto: GoodWeLiveTelemetryDTO) -> None:
        self.config = SEMSCloudConfig(
            account="owner@example.com",
            password_encoded="hash",
            station_id="station-1",
            serial_number=serial,
        )
        self._dto = dto
        self.calls = 0

    async def fetch_telemetry(self) -> GoodWeLiveTelemetryDTO:
        self.calls += 1
        return self._dto


def test_connected_sites_matches_cloud_serial_and_store_roundtrip():
    engine = create_db_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    factory = create_session_factory(engine)
    try:
        u1, u2, u3 = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        with factory() as session:
            session.add(User(id=u1, email="gw@example.com", password_hash="x", name="GW"))
            session.add(User(id=u2, email="other@example.com", password_hash="x", name="Other"))
            session.add(User(id=u3, email="gw2@example.com", password_hash="x", name="GW2"))
            s1 = Site(
                user_id=u1, name="GW", address="A", city="Lahore",
                pv_kwp=Decimal("7.02"), battery_kwh=Decimal("5.12"),
                inverter_make="GoodWe", inverter_serial="9010KESC253L0146",
                inverter_host=None,
                tariff_category="TOU_A1B", prosumer_regime="GRANDFATHERED_NET_METERING",
                sanctioned_load_kw=Decimal("10"),
            )
            s2 = Site(
                user_id=u2, name="OtherMake", address="B", city="Lahore",
                pv_kwp=Decimal("5.00"), battery_kwh=Decimal("5.00"),
                inverter_make="Other", inverter_serial="9010KESC253L0146",
                inverter_host=None,
                tariff_category="TOU_A1B", prosumer_regime="GRANDFATHERED_NET_METERING",
                sanctioned_load_kw=Decimal("10"),
            )
            s3 = Site(
                user_id=u3, name="OtherSerial", address="C", city="Lahore",
                pv_kwp=Decimal("5.00"), battery_kwh=Decimal("5.00"),
                inverter_make="GoodWe", inverter_serial="OTHER-SN",
                inverter_host="192.168.100.103",
                tariff_category="TOU_A1B", prosumer_regime="GRANDFATHERED_NET_METERING",
                sanctioned_load_kw=Decimal("10"),
            )
            session.add_all([s1, s2, s3])
            session.commit()
            s1_id = s1.id

        assert connected_sites(factory) == []
        assert connected_sites(factory, cloud_serial="9010kesc253l0146") == [(s1_id, "9010KESC253L0146")]

        sample = sample_from_telemetry(s1_id, _make_dto("2026-12-10T10:00:00+05:00"))
        store_sample(factory, sample)
        store_sample(factory, sample)  # idempotent duplicate
        loaded = load_samples(
            factory,
            s1_id,
            datetime(2026, 12, 10, 0, 0, tzinfo=timezone.utc),
            datetime(2026, 12, 11, 0, 0, tzinfo=timezone.utc),
        )
        assert len(loaded) == 1
        assert loaded[0].battery_power_w == -520.0
    finally:
        engine.dispose()


def test_meter_day_baseline_and_resolve_today_grid_energy():
    engine = create_db_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    factory = create_session_factory(engine)
    try:
        u1 = uuid.uuid4()
        with factory() as session:
            session.add(User(id=u1, email="meter@example.com", password_hash="x", name="M"))
            s1 = Site(
                user_id=u1, name="MeterSite", address="A", city="Lahore",
                pv_kwp=Decimal("7.02"), battery_kwh=Decimal("5.12"),
                inverter_make="GoodWe", inverter_serial="9010KESC253L0146",
                inverter_host=None,
                tariff_category="TOU_A1B", prosumer_regime="GRANDFATHERED_NET_METERING",
                sanctioned_load_kw=Decimal("10"),
            )
            session.add(s1)
            session.commit()
            site_id = s1.id

        day_start = datetime(2026, 12, 15, 0, 0, tzinfo=PKT_TZ)

        # Mid-day-only sample (10:15 PKT) does NOT qualify as midnight baseline
        store_sample(factory, sample_from_telemetry(
            site_id,
            _make_dto("2026-12-15T10:15:00+05:00", meter_exp=5630.0, meter_imp=10888.0),
        ))
        assert meter_day_baseline(factory, site_id, day_start) is None

        now_dto = _make_dto("2026-12-15T10:30:00+05:00", meter_exp=5630.6, meter_imp=10888.1)
        assert resolve_today_grid_energy(now_dto, None) == (4.0, 1.0)

        # Sample within 15 min after midnight (00:05 PKT) acts as baseline when no prior-day sample exists
        store_sample(factory, sample_from_telemetry(
            site_id,
            _make_dto("2026-12-15T00:05:00+05:00", meter_exp=5629.8, meter_imp=10886.3),
        ))
        baseline = meter_day_baseline(factory, site_id, day_start)
        assert baseline == (5629.8, 10886.3)
        assert resolve_today_grid_energy(now_dto, baseline) == (0.8, 1.8)

        # Prior-day sample at 23:55 PKT takes precedence over post-midnight sample
        store_sample(factory, sample_from_telemetry(
            site_id,
            _make_dto("2026-12-14T23:55:00+05:00", meter_exp=5629.7, meter_imp=10886.2),
        ))
        baseline_prior = meter_day_baseline(factory, site_id, day_start)
        assert baseline_prior == (5629.7, 10886.2)
        assert resolve_today_grid_energy(now_dto, baseline_prior) == (0.9, 1.9)

        # Reset / decrease against baseline falls back safely to e_day_exp / e_day_imp
        reset_dto = _make_dto("2026-12-15T10:35:00+05:00", meter_exp=10.0, meter_imp=20.0)
        assert resolve_today_grid_energy(reset_dto, baseline_prior) == (4.0, 1.0)
    finally:
        engine.dispose()


def test_fetch_site_telemetry_cloud_only_and_tenant_isolation():
    cloud_dto = _make_dto("2026-12-15T12:22:00+05:00")

    async def _run():
        cloud = _FakeCloudReader("9010KESC253L0146", cloud_dto)

        # 1. Matching serial fetches from cloud
        res = await fetch_site_telemetry(serial="9010kesc253l0146", cloud_reader=cloud)  # type: ignore[arg-type]
        assert res is cloud_dto
        assert cloud.calls == 1

        # 2. Unconfigured cloud -> InverterNotConfiguredError
        with pytest.raises(InverterNotConfiguredError):
            await fetch_site_telemetry(serial="9010KESC253L0146", cloud_reader=None)

        # 3. Different tenant serial -> InverterNotConfiguredError (never leaks owner's cloud station)
        with pytest.raises(InverterNotConfiguredError):
            await fetch_site_telemetry(serial="TENANT-SN-999", cloud_reader=cloud)  # type: ignore[arg-type]
        assert cloud.calls == 1

        # 4. Returned DTO serial mismatch -> InverterSerialMismatchError
        bad_dto = replace(cloud_dto, serial_number="WRONG-SN")
        bad_cloud = _FakeCloudReader("9010KESC253L0146", bad_dto)
        with pytest.raises(InverterSerialMismatchError):
            await fetch_site_telemetry(serial="9010KESC253L0146", cloud_reader=bad_cloud)  # type: ignore[arg-type]

    asyncio.run(_run())


def test_poll_site_stores_cloud_sample():
    engine = create_db_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    factory = create_session_factory(engine)
    try:
        u1 = uuid.uuid4()
        with factory() as session:
            session.add(User(id=u1, email="poll@example.com", password_hash="x", name="P"))
            s1 = Site(
                user_id=u1, name="PollSite", address="A", city="Lahore",
                pv_kwp=Decimal("7.02"), battery_kwh=Decimal("5.12"),
                inverter_make="GoodWe", inverter_serial="9010KESC253L0146",
                inverter_host=None,
                tariff_category="TOU_A1B", prosumer_regime="GRANDFATHERED_NET_METERING",
                sanctioned_load_kw=Decimal("10"),
            )
            session.add(s1)
            session.commit()
            site_id = s1.id

        cloud = _FakeCloudReader("9010KESC253L0146", _make_dto("2026-12-15T12:30:00+05:00"))
        asyncio.run(poll_site(factory, site_id, "9010KESC253L0146", cloud_reader=cloud))  # type: ignore[arg-type]
        loaded = load_samples(
            factory,
            site_id,
            datetime(2026, 12, 15, 0, 0, tzinfo=timezone.utc),
            datetime(2026, 12, 16, 0, 0, tzinfo=timezone.utc),
        )
        assert len(loaded) == 1
        assert loaded[0].pv_power_w == 2000.0
    finally:
        engine.dispose()


def test_postgres_engine_omits_startup_options_for_pgbouncer():
    from sqlalchemy.pool import QueuePool
    from unittest.mock import patch

    captured: dict = {}

    def _fake_create_engine(url, **kwargs):
        captured["url"] = url
        captured["kwargs"] = kwargs
        return object()

    with patch("src.api.db.session.create_engine", side_effect=_fake_create_engine):
        create_db_engine("postgresql+psycopg://user:pass@host:6543/db?sslmode=require")

    connect_args = captured["kwargs"]["connect_args"]
    assert "options" not in connect_args
    assert connect_args["prepare_threshold"] is None
    assert connect_args["connect_timeout"] == 10
    assert connect_args["keepalives"] == 1
    assert captured["kwargs"]["pool_size"] == 5
    assert captured["kwargs"]["max_overflow"] == 5


def test_session_lock_scoped_strictly_to_sqlite():
    from contextlib import nullcontext
    from unittest.mock import MagicMock
    from src.api.telemetry_logger import _session_lock, _store_lock

    sqlite_engine = create_db_engine("sqlite+pysqlite:///:memory:")
    try:
        sqlite_factory = create_session_factory(sqlite_engine)
        assert _session_lock(sqlite_factory) is _store_lock
    finally:
        sqlite_engine.dispose()

    pg_bind = MagicMock()
    pg_bind.dialect.name = "postgresql"
    pg_factory = MagicMock()
    pg_factory.kw = {"bind": pg_bind}
    ctx = _session_lock(pg_factory)
    assert ctx is not _store_lock
    assert isinstance(ctx, nullcontext)
