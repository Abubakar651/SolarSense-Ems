"""
Unit tests for GoodWe Local Live Telemetry Reader (Station LHR-RES-01).
"""

import pytest
from unittest.mock import AsyncMock, patch

from src.data_engineering.goodwe_live_reader import (
    GoodWeLiveReader,
    GoodWeLiveTelemetryDTO,
    _DTLS12SSLProxy,
    _ensure_dtls12_compat,
)


@pytest.fixture
def sample_runtime_data():
    return {
        "vgrid": 0.0,
        "fgrid": 0.0,
        "grid_mode_label": "Not connected to grid",
        "errors": "Utility Loss, Vac Failure",
        "work_mode_label": "Normal (Off-Grid)",
        "pbattery1": 2012.0,
        "battery_mode_label": "Discharge",
        "battery_soc": 89.0,
        "battery_soh": 100.0,
        "vbattery1": 52.2,
        "ibattery1": 38.5,
        "battery_temperature": 26.5,
        "vpv1": 0.0,
        "ppv1": 0.0,
        "vpv2": 0.0,
        "ppv2": 0.0,
        "ppv": 0.0,
        "house_consumption": 2012.0,
        "backup_v1": 228.3,
        "backup_ptotal": 435.0,
        "e_day": 13.2,
        "e_day_exp": 12.6,
        "e_day_imp": 0.2,
        "e_load_day": 16.1,
        "e_bat_charge_day": 0.0,
        "e_bat_discharge_day": 0.5,
        "temperature_air": 38.0,
        "temperature_radiator": 37.0,
    }


def test_goodwe_live_reader_telemetry_parsing(sample_runtime_data):
    async def _run():
        reader = GoodWeLiveReader(host="192.168.100.102")
        
        mock_inverter = AsyncMock()
        mock_inverter.model_name = "GW6000ES20"
        mock_inverter.serial_number = "9010KESC253L0146"
        mock_inverter.read_runtime_data.return_value = sample_runtime_data
        
        with patch.object(reader, "_get_connected_inverter", return_value=mock_inverter):
            telemetry = await reader.fetch_telemetry()
            
            assert isinstance(telemetry, GoodWeLiveTelemetryDTO)
            assert telemetry.model_name == "GW6000ES20"
            assert telemetry.serial_number == "9010KESC253L0146"
            assert telemetry.battery_soc_pct == 89.0
            assert telemetry.battery_soh_pct == 100.0
            assert telemetry.battery_voltage_v == 52.2
            assert telemetry.battery_power_w == -2012.0  # Discharge is negative
            assert telemetry.is_blackout is True
            assert telemetry.is_grid_connected is False
            assert telemetry.total_pv_power_w == 0.0
            assert telemetry.house_consumption_w == 2012.0
            assert telemetry.backup_voltage_v == 228.3
            assert telemetry.today_pv_kwh == 13.2
            assert telemetry.today_export_kwh == 12.6

    import asyncio
    asyncio.run(_run())


def test_goodwe_live_reader_grid_connected():
    async def _run():
        reader = GoodWeLiveReader(host="192.168.100.102")
        
        connected_data = {
            "vgrid": 230.5,
            "fgrid": 50.02,
            "grid_mode_label": "Inverter On-Grid",
            "errors": "",
            "work_mode_label": "Normal (On-Grid)",
            "pbattery1": 1500.0,
            "battery_mode_label": "Charge",
            "battery_soc": 55.0,
            "ppv": 3500.0,
            "house_consumption": 2000.0,
        }
        
        mock_inverter = AsyncMock()
        mock_inverter.model_name = "GW6000ES20"
        mock_inverter.serial_number = "9010KESC253L0146"
        mock_inverter.read_runtime_data.return_value = connected_data
        
        with patch.object(reader, "_get_connected_inverter", return_value=mock_inverter):
            telemetry = await reader.fetch_telemetry()
            
            assert telemetry.is_blackout is False
            assert telemetry.is_grid_connected is True
            assert telemetry.battery_power_w == 1500.0  # Charge is positive
            assert telemetry.battery_soc_pct == 55.0

    import asyncio
    asyncio.run(_run())


def test_goodwe_live_reader_et_modes_current_temperature_and_none_safety():
    async def _run():
        reader = GoodWeLiveReader(host="192.168.100.102")
        mock_inverter = AsyncMock()
        mock_inverter.model_name = "GW10K-ES-C10"
        mock_inverter.serial_number = "9010KESC253L0146"

        # Case 1: GoodWe ET "To be discharged" + "temperature" register + None sensors
        mock_inverter.read_runtime_data.return_value = {
            "vgrid": 231.0,
            "fgrid": None,
            "pbattery1": 1800.0,
            "ibattery1": 35.0,
            "battery_mode_label": "To be discharged",
            "battery_soc": 64.0,
            "battery_soh": None,
            "ppv": None,
            "house_consumption": 1800.0,
            "temperature": 41.5,
        }
        with patch.object(reader, "_get_connected_inverter", return_value=mock_inverter):
            t = await reader.fetch_telemetry()
            assert t.battery_power_w == -1800.0
            assert t.battery_current_a == -35.0
            assert t.inverter_temp_radiator_c == pytest.approx(41.5)
            assert t.grid_frequency_hz == 0.0
            assert t.battery_soh_pct == 100.0
            assert t.total_pv_power_w == 0.0

        # Case 2: "To be charged" with negative raw register
        mock_inverter.read_runtime_data.return_value = {
            "vgrid": 230.0,
            "pbattery1": -2100.0,
            "ibattery1": -40.0,
            "battery_mode_label": "To be charged",
            "battery_soc": 50.0,
        }
        with patch.object(reader, "_get_connected_inverter", return_value=mock_inverter):
            t = await reader.fetch_telemetry()
            assert t.battery_power_w == 2100.0
            assert t.battery_current_a == 40.0

        # Case 3: "Standby" preserves GoodWe ET inverted polarity (-raw)
        mock_inverter.read_runtime_data.return_value = {
            "vgrid": 230.0,
            "pbattery1": 50.0,
            "ibattery1": 1.0,
            "battery_mode_label": "Standby",
            "battery_soc": 80.0,
        }
        with patch.object(reader, "_get_connected_inverter", return_value=mock_inverter):
            t = await reader.fetch_telemetry()
            assert t.battery_power_w == -50.0
            assert t.battery_current_a == -1.0

    import asyncio
    asyncio.run(_run())


def test_ensure_dtls12_compat_wraps_goodwe_dtls_only():
    import OpenSSL.SSL as raw_ssl
    import goodwe.dtls as goodwe_dtls

    orig_raw_context = raw_ssl.Context
    orig_dtls_ssl = goodwe_dtls.SSL
    try:
        _ensure_dtls12_compat()
        _ensure_dtls12_compat()  # idempotent

        assert isinstance(goodwe_dtls.SSL, _DTLS12SSLProxy)
        assert raw_ssl.Context is orig_raw_context  # global OpenSSL.SSL unchanged

        with patch.object(
            raw_ssl.Context,
            "set_max_proto_version",
            autospec=True,
            side_effect=raw_ssl.Context.set_max_proto_version,
        ) as spy_max_proto:
            dtls_ctx = goodwe_dtls.SSL.Context(raw_ssl.DTLS_METHOD)
            spy_max_proto.assert_called_once_with(dtls_ctx, 0xFEFD)

        conn = raw_ssl.Connection(dtls_ctx, None)
        conn.set_connect_state()
        try:
            conn.do_handshake()
        except raw_ssl.WantReadError:
            pass
        client_hello = conn.bio_read(4096)
        assert len(client_hello) < 400
    finally:
        goodwe_dtls.SSL = orig_dtls_ssl


def test_goodwe_live_reader_resets_and_closes_on_error():
    async def _run():
        reader = GoodWeLiveReader(host="192.168.100.102")
        mock_proto = AsyncMock()
        mock_inverter = AsyncMock()
        mock_inverter._protocol = mock_proto
        mock_inverter.read_runtime_data.side_effect = RuntimeError("DTLS read failed")
        reader._inverter = mock_inverter

        with pytest.raises(RuntimeError, match="DTLS read failed"):
            await reader.fetch_telemetry()

        assert reader._inverter is None
        mock_proto.close.assert_awaited_once()

        # Explicit close() also resets a cached inverter cleanly
        mock_proto2 = AsyncMock()
        mock_inverter2 = AsyncMock()
        mock_inverter2._protocol = mock_proto2
        reader._inverter = mock_inverter2
        await reader.close()
        assert reader._inverter is None
        mock_proto2.close.assert_awaited_once()

    import asyncio
    asyncio.run(_run())


def test_goodwe_live_reader_smart_meter_totals_optional():
    async def _run():
        reader = GoodWeLiveReader(host="192.168.100.102")
        mock_inverter = AsyncMock()
        mock_inverter.model_name = "GW6000ES20"
        mock_inverter.serial_number = "9010KESC253L0146"

        mock_inverter.read_runtime_data.return_value = {
            "vgrid": 240.0,
            "meter_e_total_exp": 5630.6,
            "meter_e_total_imp": 10888.1,
        }
        with patch.object(reader, "_get_connected_inverter", return_value=mock_inverter):
            t = await reader.fetch_telemetry()
            assert t.meter_total_export_kwh == pytest.approx(5630.6)
            assert t.meter_total_import_kwh == pytest.approx(10888.1)

        mock_inverter.read_runtime_data.return_value = {
            "vgrid": 240.0,
            "meter_e_total_exp": None,
        }
        with patch.object(reader, "_get_connected_inverter", return_value=mock_inverter):
            t = await reader.fetch_telemetry()
            assert t.meter_total_export_kwh is None
            assert t.meter_total_import_kwh is None

    import asyncio
    asyncio.run(_run())
