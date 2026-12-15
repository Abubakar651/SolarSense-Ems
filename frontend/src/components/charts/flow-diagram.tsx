import { cn } from '@/lib/cn';
import { ICON_PATHS, type IconName } from '@/components/ui/icon-paths';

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
  const battery =
    chargeKw > 0
      ? `Battery charging ${chargeKw.toFixed(decimals)}`
      : dischargeKw > 0
        ? `Battery discharging ${dischargeKw.toFixed(decimals)}`
        : 'Battery idle';
  const grid =
    gridKw > 0
      ? `importing ${gridKw.toFixed(decimals)}`
      : exportKw > 0
        ? `exporting ${exportKw.toFixed(decimals)}`
        : 'idle';
  return `Energy flow. Solar produces ${solarKw.toFixed(decimals)} kilowatts. Home uses ${loadKw.toFixed(decimals)}. ${battery}. Grid ${grid}.`;
}

function Node({ x, y, icon, on }: { x: number; y: number; icon: IconName; on: boolean }) {
  return (
    <>
      <rect className={cn('node', on && 'on')} x={x - 30} y={y - 30} width="60" height="60" />
      <g
        transform={`translate(${x - 12} ${y - 12})`}
        className="ic"
        dangerouslySetInnerHTML={{ __html: ICON_PATHS[icon] }}
      />
    </>
  );
}

function Flow({
  d,
  on,
  reverse = false,
  kw = 0,
}: {
  d: string;
  on: boolean;
  reverse?: boolean;
  kw?: number;
}) {
  return (
    <path
      className={cn('ln', on && 'on', reverse && 'rev')}
      style={{ animationDuration: `${dashDuration(kw)}s` }}
      d={d}
    />
  );
}

/** Solar, home, grid and battery nodes with animated lines for the active power flows. */
export function FlowDiagram({
  solarKw,
  loadKw,
  chargeKw,
  dischargeKw = 0,
  gridKw,
  exportKw,
  soc,
  decimals = 1,
}: FlowValues) {
  const gridActive = gridKw > 0 || exportKw > 0;
  const gridValue =
    gridKw > 0
      ? `${gridKw.toFixed(decimals)} kW`
      : exportKw > 0
        ? `${exportKw.toFixed(decimals)} kW`
        : 'Idle';
  const discharging = dischargeKw > 0 && chargeKw === 0;
  const batteryActive = chargeKw > 0 || dischargeKw > 0;
  const batteryValue =
    chargeKw > 0
      ? `+${chargeKw.toFixed(decimals)} kW`
      : dischargeKw > 0
        ? `-${dischargeKw.toFixed(decimals)} kW`
        : '0 kW';

  return (
    <svg
      viewBox="0 0 360 232"
      role="img"
      aria-label={flowDescription({
        solarKw,
        loadKw,
        chargeKw,
        dischargeKw,
        gridKw,
        exportKw,
        soc,
        decimals,
      })}
    >
      <Flow d="M180 68 V118" on={solarKw > 0} kw={solarKw} />
      <Flow
        d="M82 150 H148"
        on={gridActive}
        reverse={exportKw > 0 && gridKw === 0}
        kw={gridKw || exportKw}
      />
      <Flow
        d="M212 150 H278"
        on={batteryActive}
        reverse={discharging}
        kw={chargeKw || dischargeKw}
      />
      <Node x={180} y={36} icon="sun" on={solarKw > 0} />
      <text className="nl" x="222" y="32">
        Solar
      </text>
      <text className="nv" x="222" y="50">
        {`${solarKw.toFixed(decimals)} kW`}
      </text>
      <Node x={180} y={150} icon="home" on />
      <text className="nl" x="180" y="202" textAnchor="middle">
        Home
      </text>
      <text className="nv" x="180" y="220" textAnchor="middle">
        {`${loadKw.toFixed(decimals)} kW`}
      </text>
      <Node x={50} y={150} icon="grid" on={gridActive} />
      <text className="nl" x="50" y="202" textAnchor="middle">
        {exportKw > 0 ? 'Exporting' : 'Grid'}
      </text>
      <text className="nv" x="50" y="220" textAnchor="middle">
        {gridValue}
      </text>
      <Node x={310} y={150} icon="battery" on={batteryActive} />
      <text className="nl" x="310" y="202" textAnchor="middle">
        {`Battery ${soc}%`}
      </text>
      <text className="nv" x="310" y="220" textAnchor="middle">
        {batteryValue}
      </text>
    </svg>
  );
}
