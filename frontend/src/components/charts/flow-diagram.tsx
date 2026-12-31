'use client';

import { useId } from 'react';
import { cn } from '@/lib/cn';
import { ICON_PATHS, type IconName } from '@/components/ui/icon-paths';
import { FLOW_ACTIVE_KW, socColor, type FlowDetailContext, type FlowNodeId } from './flow-details';
import { FlowStage, type FlowHotspotDef } from './flow-inspector';

export interface FlowValues {
  solarKw: number;
  loadKw: number;
  chargeKw: number;
  dischargeKw?: number;
  gridKw: number;
  exportKw: number;
  soc: number;
  decimals?: 1 | 2;
}

export interface FlowDiagramProps extends FlowValues {
  /** Grid outage flag: cuts grid conduit and marks islanded mode. */
  gridDown?: boolean;
  /** Optional rich context for hover/focus/click telemetry popovers. */
  detail?: FlowDetailContext;
}

export const MAX_KW_FOR_SPEED = 6;

/** Dashes travel faster the more power flows (1.8s at idle down to 0.6s at 6 kW). */
export const dashDuration = (kw: number) => (1.8 - Math.min(kw, MAX_KW_FOR_SPEED) * 0.2).toFixed(2);

/** What the flow picture shows, for screen readers. */
export function flowDescription({
  solarKw,
  loadKw,
  chargeKw,
  dischargeKw = 0,
  gridKw,
  exportKw,
  decimals = 1,
}: FlowValues): string {
  const charging = chargeKw >= FLOW_ACTIVE_KW;
  const discharging = !charging && dischargeKw >= FLOW_ACTIVE_KW;
  const importing = gridKw >= FLOW_ACTIVE_KW;
  const exporting = !importing && exportKw >= FLOW_ACTIVE_KW;
  const battery =
    charging
      ? `Battery charging ${chargeKw.toFixed(decimals)}`
      : discharging
        ? `Battery discharging ${dischargeKw.toFixed(decimals)}`
        : 'Battery idle';
  const grid =
    importing
      ? `importing ${gridKw.toFixed(decimals)}`
      : exporting
        ? `exporting ${exportKw.toFixed(decimals)}`
        : 'idle';
  return `Energy flow. Solar produces ${solarKw.toFixed(decimals)} kilowatts. Home uses ${loadKw.toFixed(decimals)}. ${battery}. Grid ${grid}.`;
}

const DIAGRAM_HOTSPOTS: readonly FlowHotspotDef[] = [
  { id: 'solar', label: 'Solar Array', left: 41.8, top: 2.3, width: 34.5, height: 27.3, placement: 'bottom' },
  { id: 'grid', label: 'LESCO Grid', left: 5.5, top: 35.6, width: 21.8, height: 43.2, placement: 'right' },
  { id: 'inverter', label: 'GoodWe Inverter', left: 43.2, top: 37.9, width: 13.6, height: 22.7, placement: 'right' },
  { id: 'battery', label: 'LiFePO4 Battery', left: 72.3, top: 35.6, width: 22.7, height: 43.2, placement: 'left' },
  { id: 'home', label: 'Home Load', left: 41.8, top: 68.9, width: 34.5, height: 27.3, placement: 'top' },
];

const RING_R = 26;
const RING_C = 2 * Math.PI * RING_R;

function NodeTile({
  x,
  y,
  icon,
  on,
  accent,
  focused,
  dimmed,
  soc,
}: {
  x: number;
  y: number;
  icon: IconName;
  on: boolean;
  accent: string;
  focused: boolean;
  dimmed: boolean;
  soc?: number;
}) {
  const dashOffset = soc != null ? RING_C * (1 - Math.min(Math.max(soc, 0), 100) / 100) : RING_C;
  return (
    <g
      className={cn(
        'fd-node',
        on && 'is-on',
        focused && 'is-focused',
        dimmed && 'is-dimmed',
      )}
      style={{ ['--node-accent' as string]: accent }}
    >
      <circle className="fd-node-bg" cx={x} cy={y} r="30" />
      {soc != null && (
        <>
          <circle className="fd-ring-track" cx={x} cy={y} r={RING_R} />
          <circle
            className="fd-ring-fill"
            cx={x}
            cy={y}
            r={RING_R}
            stroke={accent}
            strokeDasharray={RING_C.toFixed(1)}
            strokeDashoffset={dashOffset.toFixed(1)}
            transform={`rotate(-90 ${x} ${y})`}
          />
        </>
      )}
      <g
        transform={`translate(${x - 12} ${y - 12})`}
        className="ic"
        style={{ stroke: on || focused ? accent : undefined }}
        dangerouslySetInnerHTML={{ __html: ICON_PATHS[icon] }}
      />
    </g>
  );
}

function HubLine({
  d,
  on,
  reverse = false,
  kw = 0,
  tone,
  dimmed = false,
  cut = false,
}: {
  d: string;
  on: boolean;
  reverse?: boolean;
  kw?: number;
  tone: 'solar' | 'bat-in' | 'bat-out' | 'grid-in' | 'grid-out' | 'home';
  dimmed?: boolean;
  cut?: boolean;
}) {
  const dur = `${dashDuration(kw)}s`;
  if (cut) {
    return (
      <g className={cn('hf-conduit', dimmed && 'is-dimmed')}>
        <path className="ln-base ln-cut-base" d={d} />
        <path className="ln cut" d={d} />
      </g>
    );
  }
  return (
    <g className={cn('hf-conduit', `tone-${tone}`, on && 'is-on', dimmed && 'is-dimmed')}>
      <path className="ln-base" d={d} />
      {on && (
        <>
          <path className="ln-track" d={d} />
          <path
            className={cn('ln-pulse', reverse && 'rev')}
            d={d}
            style={{ animationDuration: dur }}
          />
        </>
      )}
    </g>
  );
}

function dimmedLine(active: FlowNodeId | null, target: FlowNodeId): boolean {
  if (!active || active === 'inverter') return false;
  return active !== target;
}

/**
 * Central-hub schematic diagram routing Solar, Grid, Battery and Home through the
 * GoodWe inverter, with semantic animated conduits and interactive hover popovers.
 */
export function FlowDiagram({
  solarKw,
  loadKw,
  chargeKw,
  dischargeKw = 0,
  gridKw,
  exportKw,
  soc,
  decimals = 1,
  gridDown = false,
  detail,
}: FlowDiagramProps) {
  const uid = useId().replace(/:/g, '');
  const values: FlowValues = {
    solarKw,
    loadKw,
    chargeKw,
    dischargeKw,
    gridKw,
    exportKw,
    soc,
    decimals,
  };
  const solarActive = solarKw >= FLOW_ACTIVE_KW;
  const importing = !gridDown && gridKw >= FLOW_ACTIVE_KW;
  const exporting = !gridDown && !importing && exportKw >= FLOW_ACTIVE_KW;
  const gridActive = importing || exporting;
  const gridValue = gridDown
    ? '0 kW'
    : importing
      ? `${gridKw.toFixed(decimals)} kW`
      : exporting
        ? `${exportKw.toFixed(decimals)} kW`
        : 'Idle';
  const gridLabel = gridDown ? 'Grid down' : exporting ? 'Exporting' : 'Grid';
  const charging = chargeKw >= FLOW_ACTIVE_KW;
  const discharging = !charging && dischargeKw >= FLOW_ACTIVE_KW;
  const batteryActive = charging || discharging;
  const batteryColor = socColor(soc);
  const batteryValue =
    charging
      ? `+${chargeKw.toFixed(decimals)} kW`
      : discharging
        ? `-${dischargeKw.toFixed(decimals)} kW`
        : '0 kW';
  const invLed = gridDown
    ? '#dc2626'
    : detail?.inverter?.source === 'offline'
      ? '#64748b'
      : '#10b981';

  return (
    <FlowStage
      className="flow-stage-diagram"
      values={values}
      detail={detail}
      gridDown={gridDown}
      hotspots={DIAGRAM_HOTSPOTS}
    >
      {(activeNode) => (
        <svg
          className="flow-diagram-svg"
          viewBox="0 0 440 264"
          role="img"
          aria-label={flowDescription(values)}
        >
          <defs>
            <linearGradient id={`${uid}-hub`} x1="0" y1="0" x2="1" y2="1">
              <stop offset="0%" stopColor="#ffffff" />
              <stop offset="100%" stopColor="#eef2f7" />
            </linearGradient>
          </defs>

          {/* 4 Hub-routed semantic conduits converging at (220, 130) */}
          <HubLine
            d="M 220 72 V 106"
            on={solarActive}
            kw={solarKw}
            tone="solar"
            dimmed={dimmedLine(activeNode, 'solar')}
          />
          <HubLine
            d="M 102 130 H 196"
            on={gridActive}
            reverse={exporting}
            kw={importing ? gridKw : exportKw}
            tone={exporting ? 'grid-out' : 'grid-in'}
            dimmed={dimmedLine(activeNode, 'grid')}
            cut={gridDown}
          />
          <HubLine
            d="M 244 130 H 338"
            on={batteryActive}
            reverse={discharging}
            kw={charging ? chargeKw : dischargeKw}
            tone={discharging ? 'bat-out' : 'bat-in'}
            dimmed={dimmedLine(activeNode, 'battery')}
          />
          <HubLine
            d="M 220 154 V 188"
            on={loadKw >= FLOW_ACTIVE_KW}
            kw={loadKw}
            tone="home"
            dimmed={dimmedLine(activeNode, 'home')}
          />

          {/* Central Inverter Hub */}
          <g
            className={cn(
              'fd-hub',
              activeNode === 'inverter' && 'is-focused',
              activeNode !== null && activeNode !== 'inverter' && 'is-subtle',
            )}
          >
            <rect
              x="196"
              y="106"
              width="48"
              height="48"
              rx="12"
              fill={`url(#${uid}-hub)`}
              stroke={activeNode === 'inverter' ? '#0d1836' : '#94a3b8'}
              strokeWidth={activeNode === 'inverter' ? 2 : 1.4}
            />
            <rect x="206" y="120" width="28" height="12" rx="3" fill="#0f172a" />
            <circle cx="212.5" cy="126" r="2.2" fill={invLed} />
            <rect x="218" y="124.5" width="12" height="3" rx="1" fill="#475569" />
            <text className="fd-hub-tag" x="220" y="144" textAnchor="middle">
              INV
            </text>
          </g>

          {/* Solar (Top) */}
          <NodeTile
            x={220}
            y={42}
            icon="sun"
            on={solarActive}
            accent="#f59e0b"
            focused={activeNode === 'solar'}
            dimmed={dimmedLine(activeNode, 'solar')}
          />
          <text className="nl" x="262" y="38">
            Solar
          </text>
          <text className="nv" x="262" y="56">
            {`${solarKw.toFixed(decimals)} kW`}
          </text>

          {/* Grid (Left) */}
          <NodeTile
            x={72}
            y={130}
            icon="grid"
            on={gridActive}
            accent={gridDown ? '#dc2626' : exporting ? '#059669' : '#2563eb'}
            focused={activeNode === 'grid'}
            dimmed={dimmedLine(activeNode, 'grid')}
          />
          <text className={cn('nl', gridDown && 'is-bad')} x="72" y="180" textAnchor="middle">
            {gridLabel}
          </text>
          <text className="nv" x="72" y="198" textAnchor="middle">
            {gridValue}
          </text>

          {/* Battery (Right) with circular SoC progress ring */}
          <NodeTile
            x={368}
            y={130}
            icon="battery"
            on={batteryActive}
            accent={batteryColor}
            focused={activeNode === 'battery'}
            dimmed={dimmedLine(activeNode, 'battery')}
            soc={soc}
          />
          <text className="nl" x="368" y="180" textAnchor="middle">
            {`Battery ${soc}%`}
          </text>
          <text className="nv" x="368" y="198" textAnchor="middle">
            {batteryValue}
          </text>

          {/* Home (Bottom) */}
          <NodeTile
            x={220}
            y={218}
            icon="home"
            on={loadKw >= FLOW_ACTIVE_KW}
            accent="#1e3a8a"
            focused={activeNode === 'home'}
            dimmed={dimmedLine(activeNode, 'home')}
          />
          <text className="nl" x="262" y="214">
            Home
          </text>
          <text className="nv" x="262" y="232">
            {`${loadKw.toFixed(decimals)} kW`}
          </text>
        </svg>
      )}
    </FlowStage>
  );
}
