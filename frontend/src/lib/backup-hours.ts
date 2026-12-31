import type { DayPlan } from '@/types/domain/energy';
import type { InverterReading } from '@/types/domain/inverter';

/** Share of the stored energy that reaches the home when the battery discharges. */
export const DISCHARGE_EFFICIENCY = 0.95;
/** GoodWe GW10K-ES-C10 inverter standby/idle self-consumption during islanded operation (60 W). */
export const INVERTER_STANDBY_KW = 0.06;
/** Astronomical night in Lahore (20:00-04:00), when the battery alone carries the home in an outage. */
const NIGHT_HOURS = [20, 21, 22, 23, 0, 1, 2, 3];

/** The home's mean usage (kW) over the night hours of today's plan. */
export function overnightLoadKw(plan: DayPlan): number {
  const night = NIGHT_HOURS.map((hour) => plan.load[hour] as number);
  return night.reduce((sum, kw) => sum + kw, 0) / night.length;
}

/** Hours the battery could carry the home at the given hour's usage, keeping the outage reserve untouched. */
export function backupHours(plan: DayPlan, hour: number): string {
  return backupHoursAt(plan, plan.soc[hour] as number, plan.load[hour] as number);
}

/**
 * Physics-based backup runtime estimate for a battery level and load measured right now:
 * usable energy above the emergency reserve floor (adjusted for pack SOH if known),
 * times 95% discharge efficiency, divided by load + 60 W inverter standby draw.
 */
export function backupHoursAt(
  plan: DayPlan,
  socPct: number,
  loadKw: number,
  sohPct: number | null = null,
): string {
  if (loadKw <= 0) return '0.0';
  const sohFactor = sohPct != null && sohPct > 0 ? Math.min(100, sohPct) / 100 : 1;
  const effectiveCapKwh = plan.batteryCapacityKwh * sohFactor;
  const usableKwh = (socPct / 100) * effectiveCapKwh - plan.reserveFloorKwh;
  return Math.max(0, (usableKwh * DISCHARGE_EFFICIENCY) / (loadKw + INVERTER_STANDBY_KW)).toFixed(1);
}

export interface RealBackupEstimate {
  hours: string;
  sub: string;
  soc: number;
  loadKw: number;
  isLive: boolean;
}

/**
 * Unified real backup time shared across /dashboard, /outage, and /inverter.
 * Uses live SEMS+ SoC, SOH, and active backup/household load when online; falls back to the
 * plan's current hour only when replaying sample data.
 */
export function realBackupEstimate(
  plan: DayPlan,
  hour: number,
  reading: InverterReading | null,
): RealBackupEstimate {
  if (reading?.status === 'online') {
    const { data } = reading;
    const soc = Math.round(data.batterySocPct);
    const liveHouseKw = data.houseConsumptionW / 1000;
    const liveBackupKw = data.backupPowerW != null && data.backupPowerW > 20 ? data.backupPowerW / 1000 : 0;
    const loadKw = liveBackupKw > 0 ? liveBackupKw : liveHouseKw > 0 ? liveHouseKw : (plan.load[hour] as number);
    const basis = liveBackupKw > 0 ? 'backup load' : 'live load';
    const hours = backupHoursAt(plan, soc, loadKw, data.batterySohPct);
    return {
      hours,
      sub: `At ${loadKw.toFixed(2)} kW ${basis} · ${soc}% SoC`,
      soc,
      loadKw,
      isLive: true,
    };
  }
  const soc = plan.soc[hour] as number;
  const loadKw = plan.load[hour] as number;
  return {
    hours: backupHoursAt(plan, soc, loadKw),
    sub: `At ${loadKw.toFixed(1)} kW planned load · ${soc}% SoC`,
    soc,
    loadKw,
    isLive: false,
  };
}
