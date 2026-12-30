import { describe, expect, it, vi } from 'vitest';
import * as httpClient from '@/services/http/client';
import { ApiError } from '@/services/http/client';
import type { InverterLiveDto } from '@/services/http/dto';
import { inverterHttp, toInverterReading } from '@/services/repositories/inverter/inverter.http';
import { inverterMock } from '@/services/repositories/inverter/inverter.mock';
import { batteryFlow, flowValues, gridFlow, reading, readingTime } from './view-model';

describe('batteryFlow', () => {
  it('reads positive power as charging and negative as discharging', () => {
    expect(batteryFlow(1200)).toBe('Charging at 1.20 kW');
    expect(batteryFlow(-2500)).toBe('Discharging at 2.50 kW');
    expect(batteryFlow(0)).toBe('Idle');
  });
});

describe('gridFlow', () => {
  it('reads positive power as exporting and negative as importing', () => {
    expect(gridFlow({ gridActivePowerW: 3100, isGridConnected: true })).toBe('Exporting 3.10 kW');
    expect(gridFlow({ gridActivePowerW: -850, isGridConnected: true })).toBe('Importing 0.85 kW');
    expect(gridFlow({ gridActivePowerW: 0, isGridConnected: true })).toBe('Not exchanging power');
  });

  it('reports a blackout whatever the last power was', () => {
    expect(gridFlow({ gridActivePowerW: -850, isGridConnected: false })).toBe('Grid is down');
  });
});

describe('reading', () => {
  it('shows a dash for a value the inverter did not report, not 0', () => {
    expect(reading(null, '°C')).toBe('—');
    expect(reading(0, '°C')).toBe('0.0 °C');
    expect(reading(51.24, 'V')).toBe('51.2 V');
  });
});

describe('readingTime', () => {
  it('shows the inverter local date and time', () => {
    expect(readingTime('2026-10-27T02:10:00+05:00')).toBe('Oct 27, 02:10');
  });
});

describe('flowValues', () => {
  it('converts inverter sign conventions into flow-diagram values', () => {
    expect(
      flowValues({
        totalPvPowerW: 2400,
        houseConsumptionW: 850,
        batteryPowerW: 1200,
        gridActivePowerW: -600,
        batterySocPct: 73.6,
      } as Parameters<typeof flowValues>[0]),
    ).toEqual({
      solarKw: 2.4,
      loadKw: 0.85,
      chargeKw: 1.2,
      dischargeKw: 0,
      gridKw: 0.6,
      exportKw: 0,
      soc: 74,
    });
  });

  it('reads a discharging battery and exporting grid as zero charge/grid', () => {
    expect(
      flowValues({
        totalPvPowerW: 0,
        houseConsumptionW: 500,
        batteryPowerW: -500,
        gridActivePowerW: 300,
        batterySocPct: 40,
      } as Parameters<typeof flowValues>[0]),
    ).toEqual({
      solarKw: 0,
      loadKw: 0.5,
      chargeKw: 0,
      dischargeKw: 0.5,
      gridKw: 0,
      exportKw: 0.3,
      soc: 40,
    });
  });
});

describe('inverterHttp blackout and serial mismatch handling', () => {
  it('preserves 0 V and 0 Hz during an active blackout instead of masking them as null', () => {
    const dto = {
      timestamp_iso: '2026-10-27T02:10:00+05:00',
      model_name: 'GW10K-ES-C10',
      serial_number: '9010KESC253L0146',
      battery_soc_pct: 60,
      battery_soh_pct: 100,
      battery_voltage_v: 52.0,
      battery_current_a: -20.0,
      battery_power_w: -1040,
      battery_mode: 'Discharge',
      battery_temp_c: 26,
      total_pv_power_w: 0,
      pv1_power_w: 0,
      pv2_power_w: 0,
      house_consumption_w: 1040,
      grid_voltage_v: 0,
      grid_frequency_hz: 0,
      grid_active_power_w: 0,
      grid_mode: 'Not connected',
      is_grid_connected: false,
      is_blackout: true,
      backup_voltage_v: 230,
      backup_power_w: 1040,
      work_mode: 'Normal (Off-Grid)',
      today_pv_kwh: 10,
      today_export_kwh: 2,
      today_import_kwh: 1,
      today_load_kwh: 8,
      today_battery_charge_kwh: 2,
      today_battery_discharge_kwh: 1,
      inverter_temp_air_c: 35,
      inverter_temp_radiator_c: 38,
    } satisfies InverterLiveDto;

    const mapped = toInverterReading(dto);
    expect(mapped.status).toBe('online');
    if (mapped.status === 'online') {
      expect(mapped.data.gridVoltageV).toBe(0);
      expect(mapped.data.gridFrequencyHz).toBe(0);
    }
  });

  it('returns a graceful offline status on 409 inverter_serial_mismatch', async () => {
    const spy = vi
      .spyOn(httpClient, 'apiGet')
      .mockRejectedValueOnce(new ApiError(409, 'inverter_serial_mismatch'));
    try {
      const result = await inverterHttp.getLive();
      expect(result.status).toBe('offline');
      if (result.status === 'offline') {
        expect(result.message).toContain('GoodWe SEMS+');
        expect(result.message).toContain('serial number');
        expect(result.message).not.toMatch(/IP address|same network/i);
      }
    } finally {
      spy.mockRestore();
    }
  });

  it('uses cloud-only GoodWe SEMS+ copy for 503 and 404 errors', async () => {
    const spy503 = vi.spyOn(httpClient, 'apiGet').mockRejectedValueOnce(new ApiError(503, 'offline'));
    const res503 = await inverterHttp.getLive();
    spy503.mockRestore();
    expect(res503.status).toBe('offline');
    if (res503.status === 'offline') {
      expect(res503.message).toContain('GoodWe SEMS+');
      expect(res503.message).not.toMatch(/IP address|same network/i);
    }

    const spy404 = vi
      .spyOn(httpClient, 'apiGet')
      .mockRejectedValueOnce(new ApiError(404, 'inverter_not_configured'));
    const res404 = await inverterHttp.getLive();
    spy404.mockRestore();
    expect(res404.status).toBe('offline');
    if (res404.status === 'offline') {
      expect(res404.message).toContain('GoodWe SEMS+');
      expect(res404.message).not.toMatch(/IP address|same network/i);
    }
  });
});

const result = await inverterMock.getLive();
if (result.status !== 'online') throw new Error('the sample reading is online');
const { data } = result;

describe('sample reading', () => {
  it('is the last recorded reading, labelled as a sample', () => {
    expect(result.isSample).toBe(true);
    expect(data.batterySocPct).toBe(100);
    expect(data.houseConsumptionW).toBe(850);
  });

  it('flips the recording to the live endpoint signs: importing, battery idle', () => {
    expect(data.gridActivePowerW).toBe(-850);
    expect(gridFlow(data)).toBe('Importing 0.85 kW');
    expect(batteryFlow(data.batteryPowerW)).toBe('Idle');
    expect(Object.is(data.batteryPowerW, -0)).toBe(false);
  });

  it('leaves out readings the recording does not hold', () => {
    expect(data.batterySohPct).toBeNull();
    expect(data.inverterTempRadiatorC).toBeNull();
  });
});
