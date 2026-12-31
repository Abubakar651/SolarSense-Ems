'use client';

import { useId } from 'react';
import { cn } from '@/lib/cn';
import { FLOW_ACTIVE_KW, socColor, type FlowDetailContext, type FlowNodeId } from './flow-details';
import { MAX_KW_FOR_SPEED, dashDuration, flowDescription, type FlowValues } from './flow-diagram';
import { FlowStage, type FlowHotspotDef } from './flow-inspector';

interface HouseFlowProps extends FlowValues {
  /** The grid is down: the grid wire is drawn cut and carries nothing. */
  gridDown?: boolean;
  /** Optional rich context for hover/focus/click telemetry popovers. */
  detail?: FlowDetailContext;
}

/** Exact affine projection onto the pitched front roof quad:
 *  (170,172) -> (390,172) -> (449,86) -> (229,86)
 */
function roofPoint(u: number, v: number): [number, number] {
  return [170 + 220 * u + 59 * v, 172 - 86 * v];
}

function quadPoints(u0: number, u1: number, v0: number, v1: number): string {
  const pts = [roofPoint(u0, v0), roofPoint(u1, v0), roofPoint(u1, v1), roofPoint(u0, v1)];
  return pts.map(([x, y]) => `${x.toFixed(1)},${y.toFixed(1)}`).join(' ');
}

/** Exact affine projection onto the right gable side wall:
 *  (390,270) -> (508,250) -> (508,152) -> (390,172)
 */
function gablePoint(u: number, yOffsetFromBase: number): [number, number] {
  return [390 + 118 * u, 270 - 20 * u - yOffsetFromBase];
}

function gableQuad(u0: number, u1: number, h0: number, h1: number): string {
  const pts = [
    gablePoint(u0, h0),
    gablePoint(u1, h0),
    gablePoint(u1, h1),
    gablePoint(u0, h1),
  ];
  return pts.map(([x, y]) => `${x.toFixed(1)},${y.toFixed(1)}`).join(' ');
}

const PANEL_COLS = 6;
const PANEL_ROWS = 2;
const PV_PANELS: Array<{ key: string; points: string; midLine: string }> = [];
for (let r = 0; r < PANEL_ROWS; r++) {
  const v0 = r === 0 ? 0.14 : 0.54;
  const v1 = r === 0 ? 0.47 : 0.87;
  for (let c = 0; c < PANEL_COLS; c++) {
    const u0 = 0.06 + c * 0.148;
    const u1 = u0 + 0.132;
    const [mx0, my0] = roofPoint((u0 + u1) / 2, v0);
    const [mx1, my1] = roofPoint((u0 + u1) / 2, v1);
    PV_PANELS.push({
      key: `${r}-${c}`,
      points: quadPoints(u0, u1, v0, v1),
      midLine: `M${mx0.toFixed(1)} ${my0.toFixed(1)} L${mx1.toFixed(1)} ${my1.toFixed(1)}`,
    });
  }
}

const HOTSPOTS: readonly FlowHotspotDef[] = [
  { id: 'grid', label: 'LESCO Grid', left: 6.25, top: 6.7, width: 13.1, height: 70.0, placement: 'right' },
  { id: 'solar', label: 'Solar Array', left: 26.25, top: 5.0, width: 43.75, height: 43.9, placement: 'bottom' },
  { id: 'inverter', label: 'GoodWe Inverter', left: 41.4, top: 52.5, width: 7.5, height: 13.9, placement: 'right' },
  { id: 'battery', label: 'LiFePO4 Battery', left: 49.4, top: 53.3, width: 9.1, height: 41.1, placement: 'left' },
  { id: 'home', label: 'Home Load', left: 27.2, top: 54.4, width: 13.1, height: 40.0, placement: 'right' },
];

const CONNECTED_NODES: Record<FlowNodeId, readonly FlowNodeId[]> = {
  solar: ['solar', 'inverter'],
  battery: ['battery', 'inverter'],
  grid: ['grid', 'inverter'],
  home: ['home', 'inverter'],
  inverter: ['solar', 'battery', 'grid', 'home', 'inverter'],
};

function isConduitDimmed(active: FlowNodeId | null, target: FlowNodeId): boolean {
  if (!active || active === 'inverter') return false;
  return active !== target;
}

function isNodeDimmed(active: FlowNodeId | null, id: FlowNodeId): boolean {
  if (!active) return false;
  return !CONNECTED_NODES[active].includes(id);
}

interface ConduitProps {
  d: string;
  kw: number;
  on: boolean;
  reverse?: boolean;
  tone: 'solar' | 'bat-in' | 'bat-out' | 'grid-in' | 'grid-out' | 'home';
  dimmed?: boolean;
  cut?: boolean;
}

function Conduit({ d, kw, on, reverse = false, tone, dimmed = false, cut = false }: ConduitProps) {
  const dur = `${dashDuration(kw)}s`;
  const strokeWidth = on ? Math.min(4.2, 2.2 + Math.min(kw, MAX_KW_FOR_SPEED) * 0.32) : 2;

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
          <path
            className="ln-track"
            d={d}
            style={{ strokeWidth: strokeWidth.toFixed(2) }}
          />
          <path
            className={cn('ln-pulse', reverse && 'rev')}
            d={d}
            style={{
              strokeWidth: (strokeWidth + 0.6).toFixed(2),
              animationDuration: dur,
            }}
          />
        </>
      )}
    </g>
  );
}

/**
 * Pure 2.5D architectural vector SVG of Station LHR-RES-01 (904-A JT).
 * No WebGL, no raster images — CSS-themed, crisp at any DPR, with live
 * energy conduits and interactive hover/focus/tap telemetry popovers.
 */
export function HouseFlow({ gridDown = false, detail, ...values }: HouseFlowProps) {
  const uid = useId().replace(/:/g, '');
  const {
    solarKw,
    loadKw,
    chargeKw,
    dischargeKw = 0,
    gridKw,
    exportKw,
    soc,
    decimals = 1,
  } = values;

  const clampedSoc = Math.min(Math.max(soc, 0), 100);
  const solarActive = solarKw >= FLOW_ACTIVE_KW;
  const sunStrength = Math.min(solarKw, MAX_KW_FOR_SPEED) / MAX_KW_FOR_SPEED;
  const importing = !gridDown && gridKw >= FLOW_ACTIVE_KW;
  const exporting = !gridDown && !importing && exportKw >= FLOW_ACTIVE_KW;
  const gridActive = importing || exporting;
  const charging = chargeKw >= FLOW_ACTIVE_KW;
  const discharging = !charging && dischargeKw >= FLOW_ACTIVE_KW;
  const batteryActive = charging || discharging;
  const batteryColor = socColor(clampedSoc);
  const litSegments = Math.round(clampedSoc / 10);

  const hour = detail?.inverter?.hour;
  const isNight = solarKw <= 0.02 && (hour === undefined || hour >= 18 || hour < 6);
  const sceneMood = gridDown ? 'blackout' : isNight ? 'night' : 'day';
  const offline = detail?.inverter?.source === 'offline';

  const batteryValue =
    charging
      ? `+${chargeKw.toFixed(decimals)} kW`
      : discharging
        ? `-${dischargeKw.toFixed(decimals)} kW`
        : '0 kW';
  const batteryStateTag = charging ? 'Charge' : discharging ? 'Discharge' : 'Idle';

  const gridName = gridDown ? 'Grid down' : exporting ? 'Exporting' : 'Grid';
  const gridValue = gridDown
    ? '0 kW'
    : importing
      ? `${gridKw.toFixed(decimals)} kW`
      : exporting
        ? `${exportKw.toFixed(decimals)} kW`
        : 'Idle';

  const invLedColor = gridDown ? '#dc2626' : offline ? '#64748b' : '#10b981';

  return (
    <FlowStage
      className="flow-stage-house"
      values={values}
      detail={detail}
      gridDown={gridDown}
      hotspots={HOTSPOTS}
    >
      {(activeNode) => (
        <svg
          className={cn('house-flow', `mood-${sceneMood}`)}
          viewBox="0 0 640 360"
          role="img"
          aria-label={flowDescription(values)}
        >
          <defs>
            <linearGradient id={`${uid}-sky-day`} x1="0" y1="0" x2="0" y2="1">
              <stop offset="0%" stopColor="#f3f7fc" />
              <stop offset="100%" stopColor="#e8f0f9" />
            </linearGradient>
            <linearGradient id={`${uid}-sky-night`} x1="0" y1="0" x2="0" y2="1">
              <stop offset="0%" stopColor="#eaeff6" />
              <stop offset="100%" stopColor="#dde5f0" />
            </linearGradient>
            <linearGradient id={`${uid}-sky-bad`} x1="0" y1="0" x2="0" y2="1">
              <stop offset="0%" stopColor="#fcf2f2" />
              <stop offset="100%" stopColor="#f4e6e6" />
            </linearGradient>

            <linearGradient id={`${uid}-plinth`} x1="0" y1="0" x2="0" y2="1">
              <stop offset="0%" stopColor="#dfe7f1" />
              <stop offset="100%" stopColor="#cbd5e1" />
            </linearGradient>
            <linearGradient id={`${uid}-wall-front`} x1="0" y1="0" x2="0" y2="1">
              <stop offset="0%" stopColor="#ffffff" />
              <stop offset="100%" stopColor="#f1f5f9" />
            </linearGradient>
            <linearGradient id={`${uid}-wall-side`} x1="0" y1="0" x2="1" y2="1">
              <stop offset="0%" stopColor="#e2e8f0" />
              <stop offset="100%" stopColor="#cbd5e1" />
            </linearGradient>
            <linearGradient id={`${uid}-roof`} x1="0" y1="0" x2="0" y2="1">
              <stop offset="0%" stopColor="#475569" />
              <stop offset="100%" stopColor="#334155" />
            </linearGradient>
            <linearGradient id={`${uid}-panel`} x1="0" y1="0" x2="1" y2="1">
              <stop offset="0%" stopColor="#1e3a6e" />
              <stop offset="52%" stopColor="#0f2347" />
              <stop offset="100%" stopColor="#09152c" />
            </linearGradient>
            <linearGradient id={`${uid}-panel-sheen`} x1="0" y1="0" x2="1" y2="0.6">
              <stop offset="0%" stopColor="#fef3c7" stopOpacity="0.65" />
              <stop offset="45%" stopColor="#f59e0b" stopOpacity="0.16" />
              <stop offset="100%" stopColor="#f59e0b" stopOpacity="0" />
            </linearGradient>
            <linearGradient id={`${uid}-win-on`} x1="0" y1="0" x2="0" y2="1">
              <stop offset="0%" stopColor="#fef3c7" />
              <stop offset="55%" stopColor="#fde68a" />
              <stop offset="100%" stopColor="#fcd34d" />
            </linearGradient>
            <linearGradient id={`${uid}-win-off`} x1="0" y1="0" x2="0" y2="1">
              <stop offset="0%" stopColor="#cbd5e1" />
              <stop offset="100%" stopColor="#94a3b8" />
            </linearGradient>
            <linearGradient id={`${uid}-bat-body`} x1="0" y1="0" x2="1" y2="0">
              <stop offset="0%" stopColor="#ffffff" />
              <stop offset="100%" stopColor="#e2e8f0" />
            </linearGradient>
            <radialGradient id={`${uid}-sun-halo`} cx="50%" cy="50%" r="50%">
              <stop offset="0%" stopColor="#f59e0b" stopOpacity="0.45" />
              <stop offset="100%" stopColor="#f59e0b" stopOpacity="0" />
            </radialGradient>

            <filter id={`${uid}-soft-shadow`} x="-15%" y="-15%" width="130%" height="140%">
              <feDropShadow dx="0" dy="3" stdDeviation="3" floodColor="#0f172a" floodOpacity="0.12" />
            </filter>
            <filter id={`${uid}-glow`} x="-25%" y="-25%" width="150%" height="150%">
              <feGaussianBlur stdDeviation="2.4" result="blur" />
              <feMerge>
                <feMergeNode in="blur" />
                <feMergeNode in="SourceGraphic" />
              </feMerge>
            </filter>
            <clipPath id={`${uid}-gable-clip`}>
              <polygon points="396,170 449,96 502,152 502,248 396,266" />
            </clipPath>
          </defs>

          {/* Ambient backdrop stage */}
          <rect
            x="0"
            y="0"
            width="640"
            height="360"
            rx="14"
            fill={
              sceneMood === 'blackout'
                ? `url(#${uid}-sky-bad)`
                : sceneMood === 'night'
                  ? `url(#${uid}-sky-night)`
                  : `url(#${uid}-sky-day)`
            }
          />
          {/* Subtle architectural horizon grid */}
          <line x1="24" y1="270" x2="616" y2="270" stroke="rgba(15,23,42,0.06)" strokeWidth="1" />

          {/* Architectural ground plinth */}
          <g className="hf-plinth">
            <polygon points="36,272 152,250 598,250 518,284 36,284" fill="#e6edf5" />
            <polygon points="36,284 518,284 518,290 36,290" fill={`url(#${uid}-plinth)`} />
            <polygon points="518,284 598,250 598,256 518,290" fill="#b8c5d6" />
            {/* Soft contact shadow beneath house */}
            <polygon points="164,274 394,274 512,252 280,252" fill="rgba(15,23,42,0.09)" />
          </g>

          {/* Celestial indicator: Sun (generating) or subtle Crescent Moon (night) */}
          <g
            className={cn('hf-sky-orb', solarActive && 'is-on', isNodeDimmed(activeNode, 'solar') && 'is-dimmed')}
            transform="translate(556, 56)"
          >
            {solarActive ? (
              <>
                <circle
                  r={30 + sunStrength * 10}
                  fill={`url(#${uid}-sun-halo)`}
                  style={{ opacity: 0.45 + sunStrength * 0.55 }}
                />
                <circle r="15" fill="#f59e0b" />
                {[0, 45, 90, 135, 180, 225, 270, 315].map((deg) => (
                  <line
                    key={deg}
                    x1="0"
                    y1="-20"
                    x2="0"
                    y2="-25"
                    stroke="#f59e0b"
                    strokeWidth="2.2"
                    strokeLinecap="round"
                    transform={`rotate(${deg})`}
                  />
                ))}
              </>
            ) : isNight ? (
              <>
                <circle r="22" fill="rgba(148,163,184,0.12)" />
                <path
                  d="M 4 -14 A 14 14 0 1 0 14 8 A 11 11 0 1 1 4 -14 Z"
                  fill="#64748b"
                  opacity="0.72"
                />
                <circle cx="-13" cy="-10" r="1.4" fill="#94a3b8" />
                <circle cx="15" cy="-11" r="1.1" fill="#94a3b8" />
              </>
            ) : (
              <>
                <circle r="14" fill="#cbd5e1" opacity="0.7" />
                {[0, 45, 90, 135, 180, 225, 270, 315].map((deg) => (
                  <line
                    key={deg}
                    x1="0"
                    y1="-19"
                    x2="0"
                    y2="-23"
                    stroke="#94a3b8"
                    strokeWidth="1.8"
                    strokeLinecap="round"
                    transform={`rotate(${deg})`}
                  />
                ))}
              </>
            )}
          </g>

          {/* Subtle stylized background trees for architectural scale */}
          <g className="hf-trees" opacity="0.45" aria-hidden="true">
            <rect x="546" y="238" width="4" height="16" rx="1" fill="#94a3b8" />
            <ellipse cx="548" cy="222" rx="16" ry="22" fill="#cbd5e1" />
            <rect x="572" y="242" width="3.5" height="12" rx="1" fill="#94a3b8" />
            <ellipse cx="574" cy="230" rx="12" ry="16" fill="#d8e1ec" />
          </g>

          {/* LESCO Utility Pylon */}
          <g
            className={cn(
              'hf-node-group hf-pylon-group',
              activeNode === 'grid' && 'is-focused',
              isNodeDimmed(activeNode, 'grid') && 'is-dimmed',
            )}
          >
            {/* Subtle overhead incoming feeder lines fading left */}
            <path d="M 0 124 Q 40 132 70 128" fill="none" stroke="#94a3b8" strokeWidth="1" opacity="0.45" />
            <path d="M 0 144 Q 40 152 64 146" fill="none" stroke="#94a3b8" strokeWidth="1" opacity="0.4" />
            {/* Concrete footing */}
            <rect x="66" y="266" width="32" height="7" rx="1.5" fill="#94a3b8" />
            {/* Tapered lattice structure */}
            <path
              d="M 70 266 L 78 116 L 86 116 L 94 266"
              fill="none"
              stroke="#475569"
              strokeWidth="2.4"
              strokeLinejoin="round"
            />
            <path
              d="M 72 246 L 90 226 M 92 246 L 74 226 M 74 222 L 88 202 M 90 222 L 76 202 M 76 198 L 86 178 M 88 198 L 78 178 M 77 174 L 85 154 M 87 174 L 79 154"
              fill="none"
              stroke="#64748b"
              strokeWidth="1.2"
              opacity="0.8"
            />
            {/* Dual crossarms */}
            <rect x="60" y="126" width="44" height="4" rx="1" fill="#334155" />
            <rect x="54" y="144" width="56" height="4" rx="1" fill="#334155" />
            {/* Insulators */}
            {[64, 82, 100].map((ix) => (
              <circle key={`t-${ix}`} cx={ix} cy="124" r="2.4" fill="#64748b" />
            ))}
            {[58, 74, 90, 106].map((ix) => (
              <circle key={`b-${ix}`} cx={ix} cy="142" r="2.4" fill="#64748b" />
            ))}
          </g>

          {/* Main 2.5D Architectural House Massing */}
          <g className="hf-house">
            {/* Front sunlit facade */}
            <rect
              x="170"
              y="172"
              width="220"
              height="98"
              fill={`url(#${uid}-wall-front)`}
              stroke="#cbd5e1"
              strokeWidth="1.2"
            />
            {/* Eave soffit shadow strip */}
            <rect x="170" y="172" width="220" height="9" fill="#0f172a" opacity="0.06" />

            {/* Right shaded gable side wall */}
            <polygon
              points="390,172 508,152 508,250 390,270"
              fill={`url(#${uid}-wall-side)`}
              stroke="#cbd5e1"
              strokeWidth="1.2"
            />
            {/* Upper gable triangle */}
            <polygon
              points="390,172 449,86 508,152"
              fill="#d6dee9"
              stroke="#cbd5e1"
              strokeWidth="1.2"
            />

            {/* Double-height glass gable windows (warm interior glow when load > 0) */}
            <g
              className={cn(
                'hf-node-group',
                activeNode === 'home' && 'is-focused',
                isNodeDimmed(activeNode, 'home') && 'is-dimmed',
              )}
              clipPath={`url(#${uid}-gable-clip)`}
            >
              {/* Left tall glass pane */}
              <polygon
                points={gableQuad(0.11, 0.48, 8, 150)}
                fill={loadKw > 0 ? `url(#${uid}-win-on)` : `url(#${uid}-win-off)`}
                stroke="#64748b"
                strokeWidth="1.6"
              />
              {/* Right tall glass pane */}
              <polygon
                points={gableQuad(0.52, 0.89, 8, 150)}
                fill={loadKw > 0 ? `url(#${uid}-win-on)` : `url(#${uid}-win-off)`}
                stroke="#64748b"
                strokeWidth="1.6"
              />
              {/* Interior horizontal mezzanine slab mullion */}
              <line
                x1={gablePoint(0.1, 66)[0]}
                y1={gablePoint(0.1, 66)[1]}
                x2={gablePoint(0.9, 66)[0]}
                y2={gablePoint(0.9, 66)[1]}
                stroke="#475569"
                strokeWidth="3"
              />
              {/* Subtle warm interior pendant lamp when home is powered */}
              {loadKw > 0 && (
                <>
                  <line x1="449" y1="112" x2="449" y2="128" stroke="#92400e" strokeWidth="1" opacity="0.5" />
                  <path d="M 442 132 Q 449 124 456 132 Z" fill="#b45309" opacity="0.45" />
                </>
              )}
            </g>

            {/* Architectural entry door + sidelight + porch sconce */}
            <g className={cn('hf-node-group', isNodeDimmed(activeNode, 'home') && 'is-dimmed')}>
              <rect x="194" y="202" width="44" height="68" rx="1" fill="#e2e8f0" stroke="#94a3b8" strokeWidth="1" />
              <rect x="197" y="205" width="28" height="65" fill="#1e293b" />
              <rect
                x="227"
                y="205"
                width="8"
                height="65"
                fill={loadKw > 0 ? '#fde68a' : '#cbd5e1'}
              />
              <circle cx="220" cy="239" r="1.8" fill="#cbd5e1" />
              {/* Entry canopy */}
              <rect x="190" y="198" width="52" height="4" rx="1" fill="#475569" />
            </g>

            {/* Small secondary horizontal clerestory window above meter area */}
            <rect
              x="248"
              y="188"
              width="14"
              height="18"
              rx="1"
              fill={loadKw > 0 ? '#fef3c7' : '#cbd5e1'}
              stroke="#94a3b8"
              strokeWidth="1"
            />

            {/* Pitched Slate Roof Plane */}
            <g
              className={cn(
                'hf-node-group',
                activeNode === 'solar' && 'is-focused',
                isNodeDimmed(activeNode, 'solar') && 'is-dimmed',
              )}
            >
              <polygon
                points="162,172 394,172 451,84 227,84"
                fill={`url(#${uid}-roof)`}
                stroke="#334155"
                strokeWidth="1.2"
                strokeLinejoin="round"
              />
              {/* Fascia thickness edge */}
              <polygon points="162,172 394,172 394,177 162,177" fill="#1e293b" />
              {/* Right gable roof trim */}
              <polyline
                points="394,177 451,89 512,154"
                fill="none"
                stroke="#1e293b"
                strokeWidth="4.5"
                strokeLinecap="round"
                strokeLinejoin="round"
              />

              {/* 12 × 585 W Bifacial PV Array projected flush onto roof plane */}
              <polygon
                points={quadPoints(0.05, 0.945, 0.12, 0.89)}
                fill="#0b1220"
                opacity="0.35"
              />
              {PV_PANELS.map((panel) => (
                <g key={panel.key}>
                  <polygon
                    points={panel.points}
                    fill={`url(#${uid}-panel)`}
                    stroke="#64748b"
                    strokeWidth="0.7"
                  />
                  <path d={panel.midLine} stroke="rgba(148,163,184,0.28)" strokeWidth="0.6" />
                </g>
              ))}
              {/* Dynamic sunlit glass reflection proportional to live solarKw */}
              <polygon
                points={quadPoints(0.06, 0.935, 0.14, 0.87)}
                fill={`url(#${uid}-panel-sheen)`}
                style={{ opacity: solarActive ? 0.25 + sunStrength * 0.75 : 0 }}
              />
            </g>
          </g>

          {/* 4 True Hub-Routed Luminous Energy Conduits */}
          <g className="hf-conduits" filter={activeNode ? undefined : `url(#${uid}-glow)`}>
            {/* 1. Solar Array → GoodWe Inverter */}
            <Conduit
              d="M 289 162 V 194"
              kw={solarKw}
              on={solarActive}
              tone="solar"
              dimmed={isConduitDimmed(activeNode, 'solar')}
            />
            {/* 2. Grid Pylon ↔ GoodWe Inverter */}
            <Conduit
              d="M 106 146 Q 138 192 170 214 H 270"
              kw={importing ? gridKw : exportKw}
              on={gridActive}
              reverse={exporting}
              tone={exporting ? 'grid-out' : 'grid-in'}
              dimmed={isConduitDimmed(activeNode, 'grid')}
              cut={gridDown}
            />
            {/* 3. GoodWe Inverter ↔ LiFePO4 Battery */}
            <Conduit
              d="M 308 220 H 326"
              kw={charging ? chargeKw : dischargeKw}
              on={batteryActive}
              reverse={discharging}
              tone={discharging ? 'bat-out' : 'bat-in'}
              dimmed={isConduitDimmed(activeNode, 'battery')}
            />
            {/* 4. GoodWe Inverter → Home Load (right into living area) */}
            <Conduit
              d="M 308 205 H 390"
              kw={loadKw}
              on={loadKw >= FLOW_ACTIVE_KW}
              tone="home"
              dimmed={isConduitDimmed(activeNode, 'home')}
            />
          </g>

          {/* Blackout disconnect badge over cut grid conduit */}
          {gridDown && (
            <g transform="translate(142, 186)" aria-hidden="true">
              <circle r="9" fill="#dc2626" />
              <path
                d="M -3.5 -3.5 L 3.5 3.5 M 3.5 -3.5 L -3.5 3.5"
                stroke="#fff"
                strokeWidth="2"
                strokeLinecap="round"
              />
            </g>
          )}

          {/* Wall-Mounted GoodWe GW10K-ES-C10 Hybrid Inverter Hub */}
          <g
            className={cn(
              'hf-node-group hf-inv-group',
              activeNode === 'inverter' && 'is-focused',
              isNodeDimmed(activeNode, 'inverter') && 'is-dimmed',
            )}
            filter={`url(#${uid}-soft-shadow)`}
          >
            <rect
              x="270"
              y="194"
              width="38"
              height="40"
              rx="5"
              fill="#ffffff"
              stroke={activeNode === 'inverter' ? '#0d1836' : '#94a3b8'}
              strokeWidth={activeNode === 'inverter' ? 2 : 1.2}
            />
            {/* Top cooling fin band */}
            <rect x="274" y="197" width="30" height="4" rx="1" fill="#e2e8f0" />
            {/* Minimal GoodWe status panel */}
            <rect x="277" y="207" width="24" height="10" rx="2" fill="#0f172a" />
            <circle cx="282" cy="212" r="2" fill={invLedColor} />
            <rect x="287" y="210.5" width="10" height="3" rx="1" fill="#475569" />
            {/* Subtle DC/AC indicator strip */}
            <line x1="278" y1="226" x2="300" y2="226" stroke="#cbd5e1" strokeWidth="1.5" strokeLinecap="round" />
          </g>

          {/* Floor-Standing 5.12 kWh LiFePO4 Battery Pack */}
          <g
            className={cn(
              'hf-node-group hf-bat-group',
              activeNode === 'battery' && 'is-focused',
              isNodeDimmed(activeNode, 'battery') && 'is-dimmed',
            )}
            filter={`url(#${uid}-soft-shadow)`}
          >
            {/* Outer chassis */}
            <rect
              x="326"
              y="198"
              width="38"
              height="72"
              rx="4"
              fill={`url(#${uid}-bat-body)`}
              stroke={activeNode === 'battery' ? batteryColor : '#64748b'}
              strokeWidth={activeNode === 'battery' ? 2 : 1.3}
            />
            {/* Dark top cap */}
            <rect x="326" y="198" width="38" height="8" rx="4" fill="#1e293b" />
            {/* Recessed LED bar bay */}
            <rect x="332" y="211" width="26" height="53" rx="2" fill="#0f172a" />
            {/* 10 Segmented SoC LED bars */}
            {Array.from({ length: 10 }, (_, idx) => {
              const barIndex = idx + 1;
              const lit = barIndex <= litSegments;
              const y = 264 - barIndex * 5 - 1;
              return (
                <rect
                  key={barIndex}
                  x="335"
                  y={y}
                  width="20"
                  height="3.4"
                  rx="0.8"
                  fill={lit ? batteryColor : '#1e293b'}
                  style={{ opacity: lit ? 0.95 : 0.85 }}
                />
              );
            })}
            {/* 15% Emergency floor tick mark */}
            <line x1="329" y1="255" x2="332" y2="255" stroke="#dc2626" strokeWidth="1.2" />
          </g>

          {/* Architectural Dotted Leader Lines & Tabular Callouts */}
          <g className="hf-callouts">
            {/* Grid callout (top-left) */}
            <g className={cn(isNodeDimmed(activeNode, 'grid') && 'is-dimmed')}>
              <line x1="82" y1="68" x2="82" y2="112" stroke="#94a3b8" strokeWidth="1" strokeDasharray="2 3" />
              <circle cx="82" cy="112" r="2" fill="#64748b" />
              <text className="nv" x="82" y="42" textAnchor="middle">
                {gridValue}
              </text>
              <text
                className={cn('nl', gridDown && 'is-bad')}
                x="82"
                y="59"
                textAnchor="middle"
              >
                {gridName}
              </text>
            </g>

            {/* Solar callout (top-center-right) */}
            <g className={cn(isNodeDimmed(activeNode, 'solar') && 'is-dimmed')}>
              <line x1="312" y1="60" x2="312" y2="86" stroke="#94a3b8" strokeWidth="1" strokeDasharray="2 3" />
              <circle cx="312" cy="86" r="2" fill="#f59e0b" />
              <text className="nv" x="312" y="34" textAnchor="middle">
                {`${solarKw.toFixed(decimals)} kW`}
              </text>
              <text className="nl" x="312" y="51" textAnchor="middle">
                Solar
              </text>
            </g>

            {/* Home callout (bottom-left) */}
            <g className={cn(isNodeDimmed(activeNode, 'home') && 'is-dimmed')}>
              <line x1="216" y1="274" x2="216" y2="298" stroke="#94a3b8" strokeWidth="1" strokeDasharray="2 3" />
              <circle cx="216" cy="274" r="2" fill="#1e3a8a" />
              <text className="nv" x="216" y="316" textAnchor="middle">
                {`${loadKw.toFixed(decimals)} kW`}
              </text>
              <text className="nl" x="216" y="333" textAnchor="middle">
                Home
              </text>
            </g>

            {/* Battery callout (bottom-right) */}
            <g className={cn(isNodeDimmed(activeNode, 'battery') && 'is-dimmed')}>
              <line x1="345" y1="274" x2="345" y2="298" stroke="#94a3b8" strokeWidth="1" strokeDasharray="2 3" />
              <circle cx="345" cy="274" r="2" fill={batteryColor} />
              <text className="nv" x="345" y="316" textAnchor="middle">
                {batteryValue}
              </text>
              <text className="nl" x="345" y="333" textAnchor="middle">
                {`Battery ${soc}% · ${batteryStateTag}`}
              </text>
            </g>
          </g>
        </svg>
      )}
    </FlowStage>
  );
}
