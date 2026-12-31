import { realBackupEstimate } from '@/lib/backup-hours';
import { todayInKarachi } from '@/lib/freshness';
import { fmt, pad } from '@/lib/format';
import { FLOW_ACTIVE_KW, type FlowDetailContext } from '@/components/charts/flow-details';
import type { TodaySavingsDto } from '@/services/http/dto';
import type { ClockTime, DayPlan } from '@/types/domain/energy';
import type { InverterReading } from '@/types/domain/inverter';

/**
 * Where the "right now" figures come from: the plan's current hour (sample data), the inverter,
 * or the plan's current hour because the inverter can't be reached.
 */
export type NowSource = 'plan' | 'live' | 'offline';

/** Everything the dashboard shows for one moment of the day. */
export interface DashboardSnapshot {
  source: NowSource;
  grid: { label: string; tone: 'ok' | 'bad' | 'neutral' };
  solarKw: number;
  loadKw: number;
  chargeKw: number;
  dischargeKw: number;
  gridKw: number;
  /** Solar left over after the home and the battery are served. */
  exportKw: number;
  soc: number;
  batterySub: string;
  backupHours: string;
  backupSub: string;
  /** "2h 18m" until the peak window, "Now" while it lasts, "Ended" after it. */
  peakCountdown: string;
  peakNote: string;
  flowSummary: string;
}

interface PowerNow {
  solarKw: number;
  loadKw: number;
  chargeKw: number;
  dischargeKw: number;
  gridKw: number;
  exportKw: number;
  soc: number;
}

function plannedExportKw(plan: DayPlan, hour: number): number {
  if (plan.export) return plan.export[hour] as number;
  if ((plan.outageFlags?.[hour] ?? 0) === 1) return 0;
  return Math.max(0, (plan.solar[hour] as number) - (plan.load[hour] as number) - (plan.charge[hour] as number));
}

function plannedNow(plan: DayPlan, hour: number): PowerNow {
  return {
    solarKw: plan.solar[hour] as number,
    loadKw: plan.load[hour] as number,
    chargeKw: plan.charge[hour] as number,
    dischargeKw: plan.discharge?.[hour] ?? 0,
    gridKw: plan.grid[hour] as number,
    exportKw: plannedExportKw(plan, hour),
    soc: plan.soc[hour] as number,
  };
}

/** Inverter sign conventions: battery power + is charging, grid power + is exporting. */
function measuredNow(reading: Extract<InverterReading, { status: 'online' }>): PowerNow {
  const { data } = reading;
  return {
    solarKw: data.totalPvPowerW / 1000,
    loadKw: data.houseConsumptionW / 1000,
    chargeKw: Math.max(0, data.batteryPowerW) / 1000,
    dischargeKw: Math.max(0, -data.batteryPowerW) / 1000,
    gridKw: Math.max(0, -data.gridActivePowerW) / 1000,
    exportKw: Math.max(0, data.gridActivePowerW) / 1000,
    soc: Math.round(data.batterySocPct),
  };
}

function flowSummaryOf(p: PowerNow, source: NowSource): string {
  const d = source === 'live' ? 2 : 1;
  const solarOn = p.solarKw >= FLOW_ACTIVE_KW;
  const chargeOn = p.chargeKw >= FLOW_ACTIVE_KW;
  const dischargeOn = !chargeOn && p.dischargeKw >= FLOW_ACTIVE_KW;
  const gridInOn = p.gridKw >= FLOW_ACTIVE_KW;
  const gridOutOn = !gridInOn && p.exportKw >= FLOW_ACTIVE_KW;
  const lead = solarOn
    ? `Solar ${p.solarKw.toFixed(d)} kW is powering your home (${p.loadKw.toFixed(d)} kW)`
    : `Home is using ${p.loadKw.toFixed(d)} kW with no solar output`;
  return (
    lead +
    (chargeOn ? ` and charging the battery (${p.chargeKw.toFixed(d)} kW)` : '') +
    (dischargeOn ? `, with the battery supplying ${p.dischargeKw.toFixed(d)} kW` : '') +
    (gridOutOn ? `, with ${p.exportKw.toFixed(d)} kW exported to the grid` : '') +
    (gridInOn
      ? `, with ${p.gridKw.toFixed(d)} kW coming from the grid`
      : '. No grid power is being used') +
    '.'
  );
}

function batterySubOf(p: PowerNow, source: NowSource): string {
  const d = source === 'live' ? 2 : 1;
  if (p.chargeKw >= FLOW_ACTIVE_KW) {
    return source === 'live'
      ? `Charging at ${p.chargeKw.toFixed(d)} kW`
      : `Charging at ${p.chargeKw.toFixed(d)} kW from solar`;
  }
  if (p.dischargeKw >= FLOW_ACTIVE_KW) return `Powering your home at ${p.dischargeKw.toFixed(d)} kW`;
  return p.soc >= 100 ? 'Full. Ready for peak hours' : 'Idle';
}

function gridBadge(reading: InverterReading | null): DashboardSnapshot['grid'] {
  if (reading === null) return { label: 'Grid connected', tone: 'ok' };
  if (reading.status === 'offline') return { label: 'Inverter offline', tone: 'neutral' };
  return reading.data.isBlackout
    ? { label: 'Grid down', tone: 'bad' }
    : { label: 'Grid connected', tone: 'ok' };
}

/**
 * The dashboard at one moment. With an online inverter reading, the "now" figures are measured;
 * without one (sample data) or with the inverter offline, they are the plan's for the current hour.
 */
export function dashboardSnapshot(
  plan: DayPlan,
  now: ClockTime,
  reading: InverterReading | null = null,
): DashboardSnapshot {
  const { hour, minute } = now;
  const source: NowSource =
    reading === null ? 'plan' : reading.status === 'online' ? 'live' : 'offline';
  const power = reading?.status === 'online' ? measuredNow(reading) : plannedNow(plan, hour);
  const { solarKw, loadKw, chargeKw, dischargeKw, gridKw, exportKw, soc } = power;

  const minutesToPeak = plan.peakStartHour * 60 - (hour * 60 + minute);
  const peakOver = hour >= plan.peakEndHour;
  const peakCountdown =
    minutesToPeak > 0
      ? `${Math.floor(minutesToPeak / 60)}h ${minutesToPeak % 60}m`
      : peakOver
        ? 'Ended'
        : 'Now';
  // plan.soc[h] is the level at the end of hour h, so the level as the peak starts ends the hour before.
  const socAtPeak = plan.soc[plan.peakStartHour - 1] ?? soc;
  const backup = realBackupEstimate(plan, hour, reading);

  return {
    source,
    grid: gridBadge(reading),
    solarKw,
    loadKw,
    chargeKw,
    dischargeKw,
    gridKw,
    exportKw,
    soc,
    batterySub: batterySubOf(power, source),
    backupHours: backup.hours,
    backupSub: backup.sub,
    peakCountdown,
    peakNote: peakNoteOf(plan, soc, socAtPeak, minutesToPeak, peakOver, source),
    flowSummary: flowSummaryOf(power, source),
  };
}

function peakNoteOf(
  plan: DayPlan,
  soc: number,
  socAtPeak: number,
  minutesToPeak: number,
  peakOver: boolean,
  source: NowSource,
): string {
  if (source === 'offline') return 'Inverter offline — live battery level unavailable.';
  if (peakOver) return `Today's peak hours have ended. Battery at ${soc}%.`;
  if (minutesToPeak <= 0) return `Peak hours have started. Battery at ${soc}%.`;
  if (soc >= 100) return 'Battery is full and ready for the evening peak.';
  if (source === 'live') {
    return `Battery at ${soc}% now · plan targets ${socAtPeak}% by ${pad(plan.peakStartHour)}:00.`;
  }
  return `Battery should reach about ${socAtPeak}% by ${pad(plan.peakStartHour)}:00.`;
}

/** Figures for the whole sample day that do not move with the clock. */
export interface DayFacts {
  /** What the plan saves over the day compared with no solar or battery (PKR). */
  savedTodayPkr: number;
  /** Highest hourly solar output and the hour it falls in. */
  peakSolar: { kw: number; hour: number };
  peakStart: string;
}

const inPeak = (plan: DayPlan, hour: number) =>
  hour >= plan.peakStartHour && hour < plan.peakEndHour;

/** Savings (PKR) earned by the plan during one clock hour. */
function planHourSavingsPkr(plan: DayPlan, hour: number): number {
  const { peakPkr, offPeakPkr, exportPkr } = plan.tariff;
  const rate = inPeak(plan, hour) ? peakPkr : offPeakPkr;
  const load = plan.load[hour] as number;
  const exportKw = plannedExportKw(plan, hour);
  return (load - (plan.grid[hour] as number)) * rate + exportKw * exportPkr;
}

/** Planned savings (PKR) remaining from `now` until midnight, prorating the current hour. */
export function remainingPlanSavingsPkr(plan: DayPlan, now: ClockTime): number {
  let remaining = 0;
  const len = plan.solar.length;
  for (let hour = now.hour; hour < len; hour++) {
    const frac = hour === now.hour ? Math.max(0, 60 - now.minute) / 60 : 1;
    remaining += planHourSavingsPkr(plan, hour) * frac;
  }
  return remaining;
}

export interface SavedTodaySummary {
  headlinePkr: number;
  subtitle: string;
  isLive: boolean;
}

/**
 * Headline and subtitle for the dashboard "Saved today" KPI card.
 * Uses exact Decimal live so-far ToU savings when available, with projected EOD in the subtitle.
 */
export function savedTodaySummary(
  plan: DayPlan,
  now: ClockTime,
  todaySavings: TodaySavingsDto | null,
): SavedTodaySummary {
  if (!plan.isSample && todaySavings?.is_live) {
    const headlinePkr = Number(todaySavings.saved_so_far_pkr);
    const projectedEodPkr = headlinePkr + remainingPlanSavingsPkr(plan, now);
    const selfUsed = Number(todaySavings.self_used_kwh);
    const exported = Number(todaySavings.export_kwh);
    const exportPart = exported > 0 ? ` · Export ${exported.toFixed(1)} kWh` : '';
    return {
      headlinePkr,
      subtitle: `Projected EOD PKR ${fmt(projectedEodPkr)} · Self-used ${selfUsed.toFixed(1)} kWh${exportPart}`,
      isLive: true,
    };
  }
  return {
    headlinePkr: dayFacts(plan).savedTodayPkr,
    subtitle: plan.isSample ? 'vs no solar or battery' : 'Planned full-day savings',
    isLive: false,
  };
}

/**
 * Savings are the grid energy the plan avoids (usage minus grid import, at that hour's rate)
 * plus the solar left over after the home and battery, credited at the export rate.
 */
export function dayFacts(plan: DayPlan): DayFacts {
  let savedTodayPkr = 0;
  for (let hour = 0; hour < plan.solar.length; hour++) {
    savedTodayPkr += planHourSavingsPkr(plan, hour);
  }

  const peakKw = Math.max(...plan.solar);
  return {
    savedTodayPkr,
    peakSolar: { kw: peakKw, hour: plan.solar.indexOf(peakKw) },
    peakStart: `${pad(plan.peakStartHour)}:00`,
  };
}

export interface SolarPeakSummary {
  kw: number;
  timeLabel: string;
  isActual: boolean;
}

/**
 * Dynamic today's PV peak: prefers the true instantaneous 1-min peak from live
 * SEMS+ / logged telemetry, falling back to the plan's hourly forecast peak.
 */
export function solarPeakSummary(
  plan: DayPlan,
  todaySavings: TodaySavingsDto | null = null,
): SolarPeakSummary {
  if (
    !plan.isSample &&
    todaySavings?.is_live &&
    todaySavings.peak_solar_kw != null &&
    todaySavings.peak_solar_kw > 0 &&
    todaySavings.peak_solar_at
  ) {
    return {
      kw: todaySavings.peak_solar_kw,
      timeLabel: todaySavings.peak_solar_at,
      isActual: true,
    };
  }
  const { peakSolar } = dayFacts(plan);
  return {
    kw: peakSolar.kw,
    timeLabel: `${pad(peakSolar.hour)}:00`,
    isActual: false,
  };
}

/** Rich telemetry context for the interactive Energy Flow popovers on /dashboard. */
export function buildDashboardFlowDetail(
  plan: DayPlan,
  now: ClockTime,
  reading: InverterReading | null,
  snap: DashboardSnapshot,
  facts: DayFacts,
  todaySavings: TodaySavingsDto | null = null,
): FlowDetailContext {
  const live = reading?.status === 'online' ? reading.data : null;
  const solarPeak = solarPeakSummary(plan, todaySavings);
  const isPeak = inPeak(plan, now.hour);
  const activeRatePkr = isPeak ? plan.tariff.peakPkr : plan.tariff.offPeakPkr;
  const updatedAt =
    live?.timestamp != null
      ? live.timestamp.slice(11, 16)
      : undefined;

  return {
    solar: {
      ratedKwp: 7.02,
      panelCount: 12,
      peakSolarKw: solarPeak.kw,
      peakSolarHour: facts.peakSolar.hour,
      peakSolarAt: solarPeak.isActual ? solarPeak.timeLabel : null,
      peakSolarIsActual: solarPeak.isActual,
      todayPvKwh: live?.todayPvKwh,
      pv1Kw: live ? live.pv1PowerW / 1000 : null,
      pv2Kw: live ? live.pv2PowerW / 1000 : null,
    },
    battery: {
      capacityKwh: plan.batteryCapacityKwh,
      reserveFloorKwh: plan.reserveFloorKwh,
      nocturnalReservePct: 55,
      backupHours: snap.backupHours,
      statusText: snap.batterySub,
      mode: live?.batteryMode,
      voltageV: live?.batteryVoltageV ?? null,
      currentA: live?.batteryCurrentA ?? null,
      sohPct: live?.batterySohPct ?? null,
      tempC: live?.batteryTempC ?? null,
      todayChargeKwh: live?.todayBatteryChargeKwh,
      todayDischargeKwh: live?.todayBatteryDischargeKwh,
    },
    grid: {
      activeRatePkr,
      isPeak,
      exportRatePkr: plan.tariff.exportPkr,
      peakWindow: `${pad(plan.peakStartHour)}:00–${pad(plan.peakEndHour)}:00`,
      peakCountdown: snap.peakCountdown,
      gridMode: live?.gridMode,
      voltageV: live?.gridVoltageV ?? null,
      frequencyHz: live?.gridFrequencyHz ?? null,
      todayImportKwh: live?.todayImportKwh,
      todayExportKwh: live?.todayExportKwh,
    },
    home: {
      todayLoadKwh: live?.todayLoadKwh,
    },
    inverter: {
      modelName: live?.modelName ?? 'GoodWe GW10K-ES-C10',
      serialNumber: live?.serialNumber ?? '9010KESC253L0146',
      workMode: live?.workMode,
      source: snap.source,
      updatedAt,
      tempAirC: live?.inverterTempAirC ?? null,
      tempRadiatorC: live?.inverterTempRadiatorC ?? null,
      hour: now.hour,
    },
  };
}

/** A same-shaped plan of all zeros, for Dashboard/Plan while the site has no plan yet. */
export function zeroDayPlan(): DayPlan {
  const zeroHours = () => Array.from({ length: 24 }, () => 0);
  return {
    isSample: false,
    sampleDate: todayInKarachi(new Date()),
    tariff: { peakPkr: 0, offPeakPkr: 0, exportPkr: 0 },
    solar: zeroHours(),
    load: zeroHours(),
    soc: zeroHours(),
    grid: zeroHours(),
    charge: zeroHours(),
    peakStartHour: 18,
    peakEndHour: 22,
    batteryCapacityKwh: 1,
    reserveFloorKwh: 1,
    clockStart: { hour: 0, minute: 0 },
    forecast: null,
    initialSocAssumed: false,
  };
}

/**
 * Says how much of the forecast's recent history came from the inverter log, while it is less than
 * all of it. Null for sample data and once the log covers the whole history.
 */
export function forecastNote(plan: DayPlan): string | null {
  const assumed = plan.initialSocAssumed
    ? 'Starting battery level assumed (no reading near midnight).'
    : null;
  if (plan.forecast === null) return assumed;
  const { loggedHistoryHours, historyHours } = plan.forecast;
  if (loggedHistoryHours >= historyHours) return assumed;
  const days = (hours: number) => Math.floor(hours / 24);
  const history =
    `Forecast from today's weather. Only ${days(loggedHistoryHours)} of the ${days(historyHours)} days of ` +
    'recent history it needs are logged from your inverter yet, so the gaps are filled in from the hours that are and it is less accurate.';
  return assumed === null ? history : `${history} ${assumed}`;
}
