import { todayFromPlan } from '@/features/energy/today';
import { readyPlan } from '@/lib/history';
import { describe, expect, it } from 'vitest';
import { energyMock } from '@/services/repositories/energy/energy.mock';
import { curveFromPlan } from '@/services/repositories/energy/day-curve';
import { inverterMock } from '@/services/repositories/inverter/inverter.mock';
import type { InverterLive, InverterReading } from '@/types/domain/inverter';
import {
  buildDashboardFlowDetail,
  dashboardSnapshot,
  dayFacts,
  forecastNote,
  savedTodaySummary,
  solarPeakSummary,
} from './view-model';

const plan = readyPlan(await energyMock.getDayPlan());
const at = (hour: number, minute = 0) => dashboardSnapshot(plan, { hour, minute });

describe('dashboardSnapshot', () => {
  it('reads the current hour from the plan', () => {
    const snap = at(15, 42);
    expect(snap.solarKw).toBe(plan.solar[15]);
    expect(snap.loadKw).toBe(plan.load[15]);
    expect(snap.soc).toBe(plan.soc[15]);
  });

  it('counts down to the evening peak', () => {
    expect(at(15, 42).peakCountdown).toBe('2h 18m');
    expect(at(17, 59).peakCountdown).toBe('0h 1m');
  });

  it('says "Now" while the peak lasts and "Ended" after it', () => {
    expect(at(18, 0).peakCountdown).toBe('Now');
    expect(at(20, 30).peakCountdown).toBe('Now');
    expect(at(plan.peakEndHour, 5).peakCountdown).toBe('Ended');
  });

  it("names the plan's own peak start and the level planned for it", () => {
    const winter = { ...plan, peakStartHour: 17, peakEndHour: 21, soc: plan.soc.map((_, h) => (h === 16 ? 77 : 40)) };
    const snap = dashboardSnapshot(winter, { hour: 10, minute: 0 });
    expect(snap.peakNote).toBe('Battery should reach about 77% by 17:00.');
  });

  it('describes a full battery as ready for the peak', () => {
    const snap = at(15, 42);
    expect(snap.soc).toBe(100);
    expect(snap.batterySub).toBe('Full. Ready for peak hours');
    expect(snap.peakNote).toBe('Battery is full and ready for the evening peak.');
  });

  it('reports charging power while solar tops up the battery', () => {
    const snap = at(9);
    expect(snap.chargeKw).toBeGreaterThan(0);
    expect(snap.batterySub).toBe(`Charging at ${snap.chargeKw.toFixed(1)} kW from solar`);
  });

  it('never exports more solar than is left after home and battery', () => {
    for (let hour = 0; hour < 24; hour++) {
      const snap = at(hour);
      expect(snap.exportKw).toBeGreaterThanOrEqual(0);
      expect(snap.exportKw).toBeLessThanOrEqual(snap.solarKw);
    }
  });

  it('says no grid power is used when the grid is idle', () => {
    expect(at(12).flowSummary.endsWith('. No grid power is being used.')).toBe(true);
  });

  it('uses clear zero-solar phrasing when solar output is 0 kW', () => {
    const snap = at(23);
    expect(snap.solarKw).toBe(0);
    expect(snap.flowSummary).toContain('with no solar output');
    expect(snap.flowSummary).not.toContain('Solar 0.0 kW is powering');
  });

  it('gives a non-negative backup time that shrinks with a lower battery level', () => {
    expect(Number(at(15).backupHours)).toBeGreaterThan(Number(at(3).backupHours));
    for (let hour = 0; hour < 24; hour++)
      expect(Number(at(hour).backupHours)).toBeGreaterThanOrEqual(0);
  });
});

const sample = await inverterMock.getLive();
if (sample.status !== 'online') throw new Error('The inverter mock should be online');

/** An online reading with the given measured values (battery + = charging, grid + = exporting). */
const reading = (data: Partial<InverterLive>): InverterReading => ({
  ...sample,
  isSample: false,
  data: { ...sample.data, ...data },
});

describe('dashboardSnapshot with the inverter', () => {
  const live = reading({
    totalPvPowerW: 3200,
    houseConsumptionW: 1100,
    batteryPowerW: 900,
    gridActivePowerW: 1200,
    batterySocPct: 72.4,
    isBlackout: false,
  });

  it('shows measured power, not the plan', () => {
    const snap = dashboardSnapshot(plan, { hour: 3, minute: 0 }, live);
    expect(snap.source).toBe('live');
    expect([snap.solarKw, snap.loadKw, snap.chargeKw]).toEqual([3.2, 1.1, 0.9]);
    expect(snap.soc).toBe(72);
  });

  it('reads export and import from the sign of grid power', () => {
    expect(dashboardSnapshot(plan, { hour: 12, minute: 0 }, live)).toMatchObject({
      exportKw: 1.2,
      gridKw: 0,
    });
    const importing = reading({ gridActivePowerW: -800 });
    expect(dashboardSnapshot(plan, { hour: 12, minute: 0 }, importing)).toMatchObject({
      exportKw: 0,
      gridKw: 0.8,
    });
  });

  it('describes a discharging battery as powering the home', () => {
    const snap = dashboardSnapshot(
      plan,
      { hour: 20, minute: 0 },
      reading({ batteryPowerW: -1500 }),
    );
    expect(snap.dischargeKw).toBe(1.5);
    expect(snap.batterySub).toBe('Powering your home at 1.50 kW');
    expect(snap.flowSummary).toContain('the battery supplying 1.50 kW');
  });

  it('formats live battery subtext and flow summary to 2 decimals while keeping plan readings at 1 decimal', () => {
    const preciseLive = dashboardSnapshot(
      plan,
      { hour: 10, minute: 0 },
      reading({
        totalPvPowerW: 3041,
        houseConsumptionW: 329,
        batteryPowerW: 1346,
        gridActivePowerW: 1366,
      }),
    );
    expect(preciseLive.batterySub).toBe('Charging at 1.35 kW');
    expect(preciseLive.flowSummary).toContain('Solar 3.04 kW');
    expect(preciseLive.flowSummary).toContain('1.37 kW exported to the grid');

    const plannedSnap = dashboardSnapshot(plan, { hour: 9, minute: 0 });
    expect(plannedSnap.batterySub).toBe(`Charging at ${plannedSnap.chargeKw.toFixed(1)} kW from solar`);
  });

  it('respects anti-islanding export and outage arrays across snapshot, facts, today, and curve', () => {
    const islandedPlan = {
      ...plan,
      solar: plan.solar.map((_, h) => (h === 12 ? 4.0 : 0)),
      load: plan.load.map((_, h) => (h === 12 ? 1.0 : 0)),
      charge: plan.charge.map(() => 0),
      discharge: plan.solar.map((_, h) => (h === 20 ? 1.2 : 0)),
      grid: plan.grid.map(() => 0),
      export: plan.solar.map(() => 0),
      outageFlags: plan.solar.map((_, h) => (h === 12 ? 1 : 0)),
    };
    const snap = dashboardSnapshot(islandedPlan, { hour: 12, minute: 0 });
    expect(snap.exportKw).toBe(0);
    expect(dashboardSnapshot(islandedPlan, { hour: 20, minute: 0 }).dischargeKw).toBe(1.2);
    expect(dayFacts(islandedPlan).savedTodayPkr).toBeCloseTo(34.53, 2);
    const today = todayFromPlan(islandedPlan);
    expect(today.exportKwh).toBe(0);
    expect(today.battery).toEqual({ chargedKwh: 0, dischargedKwh: 1.2 });
    const curve = curveFromPlan(islandedPlan);
    expect(curve.points[12]?.gridKw).toBe(0);
    expect(curve.points[20]?.batteryKw).toBe(-1.2);
  });

  it('sizes the backup from the measured level and usage', () => {
    const snap = dashboardSnapshot(
      plan,
      { hour: 20, minute: 0 },
      reading({ batterySocPct: 50, houseConsumptionW: 1000 }),
    );
    // (0.5 × 5.12 − 0.768) × 0.95 / (1.0 + 0.04 standby)
    expect(snap.backupHours).toBe('1.6');
  });

  it("uses the plan's usage for the backup when the inverter reports no load", () => {
    const snap = dashboardSnapshot(
      plan,
      { hour: 20, minute: 0 },
      reading({ houseConsumptionW: 0 }),
    );
    expect(Number.isFinite(Number(snap.backupHours))).toBe(true);
  });

  it('flags a blackout on the grid badge', () => {
    expect(
      dashboardSnapshot(plan, { hour: 9, minute: 0 }, reading({ isBlackout: true })).grid,
    ).toEqual({
      label: 'Grid down',
      tone: 'bad',
    });
    expect(dashboardSnapshot(plan, { hour: 9, minute: 0 }, live).grid.label).toBe('Grid connected');
  });

  it("falls back to the plan's hour and says the inverter is offline when it can't be reached", () => {
    const snap = dashboardSnapshot(
      plan,
      { hour: 15, minute: 0 },
      { status: 'offline', message: 'x' },
    );
    expect(snap.source).toBe('offline');
    expect(snap.grid).toEqual({ label: 'Inverter offline', tone: 'neutral' });
    expect(snap.solarKw).toBe(plan.solar[15]);
  });

  it('keeps sample data on the plan when there is no reading', () => {
    expect(dashboardSnapshot(plan, { hour: 15, minute: 0 }).source).toBe('plan');
  });
});

describe('forecastNote', () => {
  it('explains a forecast whose history is only partly logged', () => {
    const note = forecastNote({ ...plan, forecast: { loggedHistoryHours: 48, historyHours: 192 } });
    expect(note).toContain('Only 2 of the 8 days');
  });

  it('says nothing once the whole history is logged, or for sample data', () => {
    expect(
      forecastNote({ ...plan, forecast: { loggedHistoryHours: 192, historyHours: 192 } }),
    ).toBeNull();
    expect(forecastNote(plan)).toBeNull();
  });

  it('says when the starting battery level was assumed', () => {
    expect(forecastNote({ ...plan, initialSocAssumed: true })).toBe(
      'Starting battery level assumed (no reading near midnight).',
    );
  });
});

describe('savedTodaySummary & FLOW_ACTIVE_KW deadband', () => {
  it('shows live so-far PKR savings and projected EOD subtitle when live telemetry is available', () => {
    const livePlan = { ...plan, isSample: false };
    const summary = savedTodaySummary(livePlan, { hour: 16, minute: 0 }, {
      date: '2026-12-31',
      as_of: '16:00',
      source: 'hybrid',
      is_live: true,
      saved_so_far_pkr: '412.50',
      peak_avoided_kwh: '0.000',
      peak_rate_pkr: '63.88',
      peak_savings_pkr: '0.00',
      off_peak_avoided_kwh: '3.900',
      off_peak_rate_pkr: '49.34',
      off_peak_savings_pkr: '192.43',
      export_kwh: '8.000',
      export_rate_pkr: '27.00',
      export_savings_pkr: '216.00',
      self_used_kwh: '3.900',
      solar_kwh: '12.500',
      load_kwh: '6.200',
      import_kwh: '2.300',
      peak_start_hour: 17,
      peak_end_hour: 21,
      hourly_actuals: {
        solar_kw: Array.from({ length: 24 }, () => null),
        load_kw: Array.from({ length: 24 }, () => null),
        soc_pct: Array.from({ length: 24 }, () => null),
        grid_import_kw: Array.from({ length: 24 }, () => null),
        grid_export_kw: Array.from({ length: 24 }, () => null),
      },
    });
    expect(summary.isLive).toBe(true);
    expect(summary.headlinePkr).toBeCloseTo(412.5, 2);
    expect(summary.subtitle).toContain('Projected EOD PKR');
    expect(summary.subtitle).toContain('Self-used 3.9 kWh');
    expect(summary.subtitle).toContain('Export 8.0 kWh');

    const fallback = savedTodaySummary(livePlan, { hour: 16, minute: 0 }, null);
    expect(fallback.isLive).toBe(false);
    expect(fallback.headlinePkr).toBeCloseTo(dayFacts(livePlan).savedTodayPkr, 2);
  });

  it('omits sub-5W export noise from flowSummary', () => {
    const snap = dashboardSnapshot(
      plan,
      { hour: 12, minute: 0 },
      reading({ gridActivePowerW: 3, batteryPowerW: 2 }),
    );
    expect(snap.flowSummary).not.toContain('exported to the grid');
    expect(snap.batterySub).not.toContain('Charging at 0.00 kW');
  });

  it('prefers live 1-min peak PV in solarPeakSummary and Solar popover detail with forecast fallback', () => {
    const livePlan = { ...plan, isSample: false };
    const liveReading = reading({
      totalPvPowerW: 0,
      houseConsumptionW: 600,
      batteryPowerW: 0,
      gridActivePowerW: -600,
      batterySocPct: 81,
      isBlackout: false,
    });
    const snap = dashboardSnapshot(livePlan, { hour: 17, minute: 15 }, liveReading);
    const facts = dayFacts(livePlan);
    const liveSavings = {
      date: '2026-12-31',
      as_of: '17:15',
      source: 'hybrid' as const,
      is_live: true,
      saved_so_far_pkr: '535.78',
      peak_avoided_kwh: '0.000',
      peak_rate_pkr: '63.88',
      peak_savings_pkr: '0.00',
      off_peak_avoided_kwh: '6.600',
      off_peak_rate_pkr: '49.34',
      off_peak_savings_pkr: '325.64',
      export_kwh: '8.300',
      export_rate_pkr: '25.32',
      export_savings_pkr: '210.14',
      self_used_kwh: '6.600',
      solar_kwh: '18.063',
      load_kwh: '10.000',
      import_kwh: '3.400',
      peak_start_hour: 17,
      peak_end_hour: 21,
      peak_solar_kw: 4.34,
      peak_solar_at: '12:11',
      hourly_actuals: {
        solar_kw: Array.from({ length: 24 }, () => null),
        load_kw: Array.from({ length: 24 }, () => null),
        soc_pct: Array.from({ length: 24 }, () => null),
        grid_import_kw: Array.from({ length: 24 }, () => null),
        grid_export_kw: Array.from({ length: 24 }, () => null),
      },
    };
    const actualPeak = solarPeakSummary(livePlan, liveSavings);
    expect(actualPeak).toEqual({ kw: 4.34, timeLabel: '12:11', isActual: true });
    const actualDetail = buildDashboardFlowDetail(
      livePlan,
      { hour: 17, minute: 15 },
      liveReading,
      snap,
      facts,
      liveSavings,
    );
    expect(actualDetail.solar?.peakSolarKw).toBe(4.34);
    expect(actualDetail.solar?.peakSolarAt).toBe('12:11');
    expect(actualDetail.solar?.peakSolarIsActual).toBe(true);

    const fallbackPeak = solarPeakSummary(livePlan, {
      ...liveSavings,
      peak_solar_kw: null,
      peak_solar_at: null,
    });
    expect(fallbackPeak.isActual).toBe(false);
    expect(fallbackPeak.kw).toBe(facts.peakSolar.kw);
  });
});
