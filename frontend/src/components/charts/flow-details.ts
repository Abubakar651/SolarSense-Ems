import type { FlowValues } from './flow-diagram';

export type FlowNodeId = 'solar' | 'battery' | 'grid' | 'home' | 'inverter';

export interface FlowDetailContext {
  solar?: {
    ratedKwp?: number;
    panelCount?: number;
    peakSolarKw?: number;
    peakSolarHour?: number;
    peakSolarAt?: string | null;
    peakSolarIsActual?: boolean;
    todayPvKwh?: number;
    pv1Kw?: number | null;
    pv2Kw?: number | null;
  };
  battery?: {
    capacityKwh?: number;
    reserveFloorKwh?: number;
    nocturnalReservePct?: number;
    backupHours?: string;
    statusText?: string;
    mode?: string;
    voltageV?: number | null;
    currentA?: number | null;
    sohPct?: number | null;
    tempC?: number | null;
    todayChargeKwh?: number;
    todayDischargeKwh?: number;
  };
  grid?: {
    activeRatePkr?: number;
    isPeak?: boolean;
    exportRatePkr?: number;
    peakWindow?: string;
    peakCountdown?: string;
    gridMode?: string;
    voltageV?: number | null;
    frequencyHz?: number | null;
    todayImportKwh?: number;
    todayExportKwh?: number;
  };
  home?: {
    todayLoadKwh?: number;
  };
  inverter?: {
    modelName?: string;
    serialNumber?: string;
    workMode?: string;
    source?: 'live' | 'plan' | 'offline';
    updatedAt?: string;
    tempAirC?: number | null;
    tempRadiatorC?: number | null;
    hour?: number;
  };
}

export interface FlowPopoverRow {
  label: string;
  value: string;
}

export interface FlowPopoverData {
  title: string;
  subtitle: string;
  badge: { text: string; tone: 'ok' | 'warn' | 'bad' | 'info' | 'neutral' };
  accentColor: string;
  rows: FlowPopoverRow[];
  footer?: string;
}

const DEFAULT_RATED_KWP = 7.02;
const DEFAULT_PANEL_COUNT = 12;
const DEFAULT_CAPACITY_KWH = 5.12;
const DEFAULT_FLOOR_KWH = 0.768;
const DEFAULT_NIGHT_RESERVE_PCT = 55;

const pad2 = (n: number) => String(n).padStart(2, '0');

export function computeSelfPoweredPct(loadKw: number, gridKw: number): number {
  if (loadKw <= 0) return 100;
  return Math.round(Math.max(0, Math.min(100, ((loadKw - gridKw) / loadKw) * 100)));
}

/** Minimum power (kW) treated as active flow; values below 5 W round to 0.00 kW and show as Idle. */
export const FLOW_ACTIVE_KW = 0.005;

export function describeActiveRouting(values: FlowValues, gridDown = false): string {
  const { solarKw, chargeKw, dischargeKw = 0, gridKw, exportKw, loadKw } = values;
  const solarOn = solarKw >= FLOW_ACTIVE_KW;
  const chargeOn = chargeKw >= FLOW_ACTIVE_KW;
  const dischargeOn = !chargeOn && dischargeKw >= FLOW_ACTIVE_KW;
  const gridInOn = gridKw >= FLOW_ACTIVE_KW;
  const gridOutOn = !gridInOn && exportKw >= FLOW_ACTIVE_KW;
  const loadOn = loadKw >= FLOW_ACTIVE_KW;

  if (gridDown) {
    if (solarOn && dischargeOn) return 'Solar + Battery → Home (islanded)';
    if (solarOn && chargeOn) return 'Solar → Home + Battery (islanded)';
    if (solarOn) return 'Solar → Home (islanded)';
    if (dischargeOn) return 'Battery → Home (islanded)';
    return 'Islanded · Standby';
  }
  const sources: string[] = [];
  if (solarOn) sources.push('Solar');
  if (dischargeOn) sources.push('Battery');
  if (gridInOn) sources.push('Grid');

  const sinks: string[] = [];
  if (loadOn) sinks.push('Home');
  if (chargeOn) sinks.push('Battery');
  if (gridOutOn) sinks.push('Grid');

  if (sources.length === 0) return 'Standby · No active flow';
  if (sinks.length === 0) return `${sources.join(' + ')} · Idle`;
  return `${sources.join(' + ')} → ${sinks.join(' + ')}`;
}

export function socColor(soc: number): string {
  if (soc >= 55) return '#10b981';
  if (soc >= 20) return '#f59e0b';
  return '#dc2626';
}

export function buildNodePopoverData(
  node: FlowNodeId,
  values: FlowValues,
  detail?: FlowDetailContext,
  gridDown = false,
): FlowPopoverData {
  const decimals = values.decimals ?? 1;
  const kwFmt = (v: number) => `${v.toFixed(decimals)} kW`;

  switch (node) {
    case 'solar': {
      const s = detail?.solar;
      const rated = s?.ratedKwp ?? DEFAULT_RATED_KWP;
      const panels = s?.panelCount ?? DEFAULT_PANEL_COUNT;
      const pct = rated > 0 ? Math.min(100, Math.round((values.solarKw / rated) * 100)) : 0;
      const active = values.solarKw >= FLOW_ACTIVE_KW;
      const rows: FlowPopoverRow[] = [
        { label: 'Live output', value: kwFmt(values.solarKw) },
        { label: 'Array capacity', value: `${pct}% of ${rated.toFixed(2)} kWp` },
      ];
      if (s?.pv1Kw != null && s?.pv2Kw != null) {
        rows.push({
          label: 'Strings',
          value: `PV1 ${s.pv1Kw.toFixed(2)} · PV2 ${s.pv2Kw.toFixed(2)} kW`,
        });
      }
      if (s?.peakSolarIsActual && s.peakSolarKw != null && s.peakSolarAt) {
        rows.push({
          label: 'Day peak',
          value: `${s.peakSolarKw.toFixed(2)} kW at ${s.peakSolarAt}`,
        });
      } else if (s?.peakSolarKw != null && s?.peakSolarHour != null) {
        rows.push({
          label: 'Forecast peak',
          value: `${s.peakSolarKw.toFixed(1)} kW at ${pad2(s.peakSolarHour)}:00`,
        });
      }
      if (s?.todayPvKwh != null) {
        rows.push({ label: 'Today generated', value: `${s.todayPvKwh.toFixed(1)} kWh` });
      }
      return {
        title: 'Solar Array',
        subtitle: `${panels} × 585 W bifacial PV`,
        badge: active
          ? { text: 'Generating', tone: 'warn' }
          : { text: 'No sun', tone: 'neutral' },
        accentColor: '#f59e0b',
        rows,
        footer: active ? 'DC bus feeds the GoodWe inverter.' : 'Nighttime or overcast zero output.',
      };
    }

    case 'battery': {
      const b = detail?.battery;
      const capacity = b?.capacityKwh ?? DEFAULT_CAPACITY_KWH;
      const floorKwh = b?.reserveFloorKwh ?? DEFAULT_FLOOR_KWH;
      const floorPct = Math.round((floorKwh / capacity) * 100);
      const nightPct = b?.nocturnalReservePct ?? DEFAULT_NIGHT_RESERVE_PCT;
      const storedKwh = Math.max(0, Math.min(capacity, (values.soc / 100) * capacity));
      const usableKwh = Math.max(0, storedKwh - floorKwh);
      const charging = values.chargeKw >= FLOW_ACTIVE_KW;
      const discharging = (values.dischargeKw ?? 0) >= FLOW_ACTIVE_KW && !charging;
      const flowText = charging
        ? `Charging +${kwFmt(values.chargeKw)}`
        : discharging
          ? `Discharging -${kwFmt(values.dischargeKw ?? 0)}`
          : 'Idle (0 kW)';

      const rows: FlowPopoverRow[] = [
        { label: 'State of charge', value: `${values.soc}% (${storedKwh.toFixed(2)} kWh)` },
        { label: 'Usable reserve', value: `${usableKwh.toFixed(2)} / ${(capacity - floorKwh).toFixed(2)} kWh` },
        { label: 'Live flow', value: flowText },
      ];
      if (b?.backupHours != null) {
        rows.push({ label: 'Backup duration', value: `${b.backupHours} hours` });
      }
      rows.push({
        label: 'Guardrails',
        value: `${floorPct}% floor · ${nightPct}% night`,
      });
      if (b?.voltageV != null) rows.push({ label: 'Voltage', value: `${b.voltageV.toFixed(1)} V` });
      if (b?.currentA != null) rows.push({ label: 'Current', value: `${b.currentA.toFixed(1)} A` });
      if (b?.sohPct != null) rows.push({ label: 'Health (SOH)', value: `${Math.round(b.sohPct)}%` });
      if (b?.tempC != null) rows.push({ label: 'Temperature', value: `${b.tempC.toFixed(1)} °C` });
      if (b?.todayChargeKwh != null && b?.todayDischargeKwh != null) {
        rows.push({
          label: 'Today cycle',
          value: `+${b.todayChargeKwh.toFixed(1)} / -${b.todayDischargeKwh.toFixed(1)} kWh`,
        });
      }

      return {
        title: 'LiFePO4 Battery',
        subtitle: `${capacity.toFixed(2)} kWh · 51.2 V pack`,
        badge: charging
          ? { text: 'Charging', tone: 'ok' }
          : discharging
            ? { text: 'Discharging', tone: 'warn' }
            : { text: b?.mode ?? 'Standby', tone: values.soc <= 15 ? 'bad' : 'neutral' },
        accentColor: socColor(values.soc),
        rows,
        footer: b?.statusText ?? (values.soc <= 15 ? 'At emergency reserve floor.' : undefined),
      };
    }

    case 'grid': {
      const g = detail?.grid;
      const importing = !gridDown && values.gridKw >= FLOW_ACTIVE_KW;
      const exporting = !gridDown && !importing && values.exportKw >= FLOW_ACTIVE_KW;
      const badge = gridDown
        ? { text: 'Grid down', tone: 'bad' as const }
        : exporting
          ? { text: 'Exporting', tone: 'ok' as const }
          : importing
            ? { text: 'Importing', tone: 'info' as const }
            : { text: 'Idle', tone: 'neutral' as const };
      const accentColor = gridDown ? '#dc2626' : exporting ? '#059669' : '#2563eb';
      const powerText = gridDown
        ? '0 kW (Islanded)'
        : importing
          ? `Importing ${kwFmt(values.gridKw)}`
          : exporting
            ? `Exporting ${kwFmt(values.exportKw)}`
            : '0 kW (Idle)';

      const rows: FlowPopoverRow[] = [{ label: 'Live power', value: powerText }];
      if (g?.activeRatePkr != null) {
        const tag = g.isPeak === true ? 'Peak' : g.isPeak === false ? 'Off-Peak' : '';
        rows.push({
          label: 'Active ToU rate',
          value: `${g.activeRatePkr.toFixed(2)} PKR/kWh${tag ? ` · ${tag}` : ''}`,
        });
      }
      if (g?.exportRatePkr != null) {
        rows.push({ label: 'Export credit', value: `${g.exportRatePkr.toFixed(2)} PKR/kWh` });
      }
      if (g?.peakWindow != null) {
        const cd = g.peakCountdown ? ` · ${g.peakCountdown}` : '';
        rows.push({ label: 'Peak window', value: `${g.peakWindow}${cd}` });
      }
      if (g?.voltageV != null) rows.push({ label: 'Voltage', value: `${Math.round(g.voltageV)} V` });
      if (g?.frequencyHz != null) rows.push({ label: 'Frequency', value: `${g.frequencyHz.toFixed(2)} Hz` });
      if (g?.todayImportKwh != null && g?.todayExportKwh != null) {
        rows.push({
          label: 'Today meter',
          value: `In ${g.todayImportKwh.toFixed(1)} · Out ${g.todayExportKwh.toFixed(1)} kWh`,
        });
      }

      return {
        title: 'LESCO Grid',
        subtitle: 'Tariff A-1 Time-of-Use',
        badge,
        accentColor,
        rows,
        footer: gridDown
          ? 'Anti-islanding active. Zero export to feeder.'
          : exporting
            ? 'Surplus solar credited on net metering.'
            : undefined,
      };
    }

    case 'home': {
      const h = detail?.home;
      const g = detail?.grid;
      const selfPct = computeSelfPoweredPct(values.loadKw, gridDown ? 0 : values.gridKw);
      const gridCostHr =
        !gridDown && values.gridKw > 0 && g?.activeRatePkr != null
          ? values.gridKw * g.activeRatePkr
          : 0;
      const rows: FlowPopoverRow[] = [
        { label: 'Live demand', value: kwFmt(values.loadKw) },
        { label: 'Self-powered now', value: `${selfPct}%` },
      ];
      if (g?.activeRatePkr != null) {
        rows.push({
          label: 'Grid spend rate',
          value: `${gridCostHr.toFixed(0)} PKR/hr`,
        });
      }
      if (h?.todayLoadKwh != null) {
        rows.push({ label: 'Today usage', value: `${h.todayLoadKwh.toFixed(1)} kWh` });
      }
      return {
        title: 'Home Load',
        subtitle: 'Station LHR-RES-01 · 904-A JT',
        badge:
          selfPct >= 95
            ? { text: 'Self-powered', tone: 'ok' }
            : gridDown
              ? { text: 'Backup supply', tone: 'warn' }
              : { text: `${selfPct}% solar/batt`, tone: 'info' },
        accentColor: '#1e3a8a',
        rows,
        footer:
          selfPct >= 95
            ? 'Entire household load is covered locally.'
            : 'Supplemented by utility grid import.',
      };
    }

    case 'inverter': {
      const inv = detail?.inverter;
      const sourceLabel =
        inv?.source === 'live'
          ? 'Live · SEMS+'
          : inv?.source === 'offline'
            ? 'Offline'
            : 'Planned hour';
      const rows: FlowPopoverRow[] = [
        { label: 'Routing', value: describeActiveRouting(values, gridDown) },
        { label: 'Data source', value: sourceLabel },
      ];
      if (inv?.workMode) rows.push({ label: 'Work mode', value: inv.workMode });
      if (inv?.updatedAt) rows.push({ label: 'Last sync', value: inv.updatedAt });
      if (inv?.tempAirC != null) rows.push({ label: 'Air temp', value: `${inv.tempAirC.toFixed(1)} °C` });
      if (inv?.tempRadiatorC != null) {
        rows.push({ label: 'Heatsink temp', value: `${inv.tempRadiatorC.toFixed(1)} °C` });
      }
      if (inv?.serialNumber) rows.push({ label: 'Serial', value: inv.serialNumber });
      return {
        title: 'Hybrid Inverter',
        subtitle: inv?.modelName ?? 'GoodWe GW10K-ES-C10',
        badge: gridDown
          ? { text: 'Islanded', tone: 'bad' }
          : inv?.source === 'offline'
            ? { text: 'Offline', tone: 'neutral' }
            : { text: 'Online', tone: 'ok' },
        accentColor: '#0d1836',
        rows,
        footer: 'Central AC/DC hub coordinating PV, BESS & grid.',
      };
    }
  }
}
