'use client';

import { useMemo, useState, type KeyboardEvent, type PointerEvent } from 'react';
import { useChartFrame } from '@/hooks/use-chart-frame';
import { planLayout } from '@/lib/charts/plan-layout';
import { cn } from '@/lib/cn';
import { pad } from '@/lib/format';
import { ChartTooltip, type TooltipState } from './chart-tooltip';
import {
  PlanChartStatic,
  mergePlanWithActuals,
  type PlanActualSeries,
  type PlanIntradayPoint,
  type PlanSeries,
} from './plan-chart-svg';

const ARIA_LABEL =
  'Chart of one day. Solar output as an area, home load as a line, and battery level in a strip below. Solid curves show raw actual readings up to now; dashed curves show the hourly forecast plan after now.';
const HOURS = 24;

interface PlanChartProps {
  /** Unique per chart on the page: prefixes SVG ids. */
  id: string;
  /** Matches the id of the readout paragraph rendered below the chart. */
  readoutId: string;
  series: PlanSeries & { grid: number[] };
  /** Optional logged hourly actuals overlaid solidly for past hours (`<= now.hour`). */
  actuals?: PlanActualSeries | null;
  /** Optional raw un-averaged intraday actual points (`00:00..Now`); takes priority over `actuals`. */
  intraday?: readonly PlanIntradayPoint[] | null;
  /** Sample clock; the "Now" marker follows it. */
  now: { hour: number; minute: number };
  /** Chart height in px for narrow (<480) and wide containers. */
  height: { narrow: number; wide: number };
}

interface InspectStop {
  kind: 'Actual' | 'Plan';
  time: string;
  x: number;
  solarKw: number;
  loadKw: number;
  socPct: number | null;
  gridImportKw: number;
  decimals: 1 | 2;
}

const IDLE_TIP: TooltipState = { visible: false, x: 0, y: 0, head: '', rows: [] };

/** 24-hour solar / home load / battery chart with a keyboard- and pointer-driven scrubber. */
export function PlanChart({
  id,
  readoutId,
  series,
  actuals = null,
  intraday = null,
  now,
  height,
}: PlanChartProps) {
  const { ref, width, first } = useChartFrame<HTMLDivElement>();
  const [hoveredIdx, setHoveredIdx] = useState<number | null>(null);
  const [tip, setTip] = useState<TooltipState>(IDLE_TIP);

  const useIntraday = intraday !== null && intraday.length > 0;
  const h = width < 480 ? height.narrow : height.wide;
  const merged = useMemo(
    () => mergePlanWithActuals(series, actuals, now.hour),
    [series, actuals, now.hour],
  );

  const peakPowerKw = useMemo(() => {
    if (useIntraday) {
      const lastHour = Math.floor(intraday[intraday.length - 1]!.minuteOfDay / 60);
      const futureSolar = series.solar.slice(lastHour + 1);
      const futureLoad = series.load.slice(lastHour + 1);
      return Math.max(
        0,
        ...intraday.map((p) => p.solarKw),
        ...intraday.map((p) => p.loadKw),
        ...futureSolar,
        ...futureLoad,
      );
    }
    return Math.max(0, ...merged.solar, ...merged.load);
  }, [useIntraday, intraday, series.solar, series.load, merged.solar, merged.load]);

  const layout = useMemo(() => planLayout(width, h, peakPowerKw), [width, h, peakPowerKw]);

  const stops: InspectStop[] = useMemo(() => {
    if (useIntraday) {
      const lastPt = intraday[intraday.length - 1]!;
      const lastHour = Math.floor(lastPt.minuteOfDay / 60);
      const out: InspectStop[] = intraday.map((p) => ({
        kind: 'Actual',
        time: p.time,
        x: layout.nowX(Math.floor(p.minuteOfDay / 60), p.minuteOfDay % 60),
        solarKw: p.solarKw,
        loadKw: p.loadKw,
        socPct: p.socPct,
        gridImportKw: p.gridImportKw,
        decimals: 2,
      }));
      for (let hr = lastHour + 1; hr < HOURS; hr++) {
        out.push({
          kind: 'Plan',
          time: `${pad(hr)}:00`,
          x: layout.x(hr),
          solarKw: series.solar[hr] as number,
          loadKw: series.load[hr] as number,
          socPct: series.soc[hr] as number,
          gridImportKw: series.grid[hr] as number,
          decimals: 1,
        });
      }
      return out;
    }
    return Array.from({ length: HOURS }, (_, hr) => ({
      kind: merged.isActual[hr] ? 'Actual' : 'Plan',
      time: `${pad(hr)}:00`,
      x: layout.x(hr),
      solarKw: merged.solar[hr] as number,
      loadKw: merged.load[hr] as number,
      socPct: merged.soc[hr] as number,
      gridImportKw: merged.grid[hr] as number,
      decimals: 1,
    }));
  }, [useIntraday, intraday, layout, series, merged]);

  const defaultIdx = useIntraday ? intraday.length - 1 : now.hour;
  const activeIdx = Math.max(0, Math.min(stops.length - 1, hoveredIdx ?? defaultIdx));
  const active = stops[activeIdx]!;

  const nowX = layout.nowX(now.hour, now.minute);
  const peakX = useMemo(() => {
    if (useIntraday) {
      let best = intraday[0]!;
      for (const p of intraday) if (p.solarKw > best.solarKw) best = p;
      const lastHour = Math.floor(intraday[intraday.length - 1]!.minuteOfDay / 60);
      let bestFutKw = -1;
      let bestFutHour = -1;
      for (let hr = lastHour + 1; hr < HOURS; hr++) {
        const kw = series.solar[hr] as number;
        if (kw > bestFutKw) {
          bestFutKw = kw;
          bestFutHour = hr;
        }
      }
      return best.solarKw >= bestFutKw
        ? layout.nowX(Math.floor(best.minuteOfDay / 60), best.minuteOfDay % 60)
        : layout.x(bestFutHour);
    }
    return layout.x(merged.solar.indexOf(Math.max(...merged.solar)));
  }, [useIntraday, intraday, series.solar, layout, merged.solar]);

  const showPeakLabel = Math.abs(peakX - nowX) > 56;
  const peakBandCenterX = layout.hourEdge((series.peakStartHour + series.peakEndHour) / 2);
  const nowOverlapsPeakBand = Math.abs(nowX - peakBandCenterX) < 56;
  const nowLabelOnLeft = nowX > width - 60 || width < 480;

  const show = (index: number) => {
    const i = Math.max(0, Math.min(stops.length - 1, index));
    const s = stops[i]!;
    setHoveredIdx(i);
    setTip({
      visible: true,
      x: s.x,
      y: layout.m.t + 90,
      head: `${s.kind} · ${s.time}`,
      rows: [
        { color: 'var(--c-solar)', name: 'Solar', value: `${s.solarKw.toFixed(s.decimals)} kW` },
        { color: '#fff', name: 'Home load', value: `${s.loadKw.toFixed(s.decimals)} kW` },
        {
          color: 'var(--tint-3)',
          name: 'Battery',
          value: s.socPct === null ? '—' : `${Math.round(s.socPct)}%`,
        },
        { color: '#94A3B8', name: 'Grid import', value: `${s.gridImportKw.toFixed(s.decimals)} kW` },
      ],
    });
  };
  const hide = () => {
    setHoveredIdx(null);
    setTip((current) => ({ ...current, visible: false }));
  };
  const indexAt = (event: PointerEvent<SVGRectElement>) => {
    const rect = event.currentTarget.getBoundingClientRect();
    const targetX = layout.m.l + ((event.clientX - rect.left) / rect.width) * layout.iw;
    let nearest = 0;
    let bestDist = Infinity;
    for (let i = 0; i < stops.length; i++) {
      const dist = Math.abs(stops[i]!.x - targetX);
      if (dist < bestDist) {
        bestDist = dist;
        nearest = i;
      }
    }
    return nearest;
  };
  const onKeyDown = (event: KeyboardEvent<SVGRectElement>) => {
    const stride = event.shiftKey ? 6 : 1;
    const step = { ArrowRight: stride, ArrowLeft: -stride }[event.key];
    if (step !== undefined) show(activeIdx + step);
    else if (event.key === 'Home') show(0);
    else if (event.key === 'End') show(stops.length - 1);
    else return;
    event.preventDefault();
  };

  const socText = active.socPct === null ? '—' : `${Math.round(active.socPct)}%`;
  const readout = [
    `${active.kind} · ${active.time}`,
    ` · Solar `,
    `${active.solarKw.toFixed(active.decimals)} kW`,
    ` · Home load `,
    `${active.loadKw.toFixed(active.decimals)} kW`,
    ` · Battery `,
    socText,
    ` · Grid import `,
    `${active.gridImportKw.toFixed(active.decimals)} kW`,
  ];

  return (
    <>
      <div className={cn('chart', first && 'first')} id={id} ref={ref}>
        {width > 0 && (
          <svg viewBox={`0 0 ${width} ${h}`}>
            <g role="img" aria-label={ARIA_LABEL}>
              <PlanChartStatic
                id={id}
                w={width}
                h={h}
                layout={layout}
                series={series}
                merged={merged}
                intraday={intraday}
                showPeakLabel={showPeakLabel}
              />
              <line
                x1={nowX}
                x2={nowX}
                y1={layout.m.t}
                y2={layout.batteryBottom}
                stroke="var(--text)"
                strokeDasharray="3 4"
              />
              <text
                x={nowX}
                y={nowOverlapsPeakBand ? layout.m.t + 26 : layout.m.t + 12}
                dx={nowLabelOnLeft ? -5 : 5}
                textAnchor={nowLabelOnLeft ? 'end' : 'start'}
                className="em"
              >
                Now
              </text>
              <circle className="nowring" cx={nowX} cy={layout.m.t} r="3.5" />
              <circle cx={nowX} cy={layout.m.t} r="3.5" style={{ fill: 'var(--text)' }} />
            </g>
            <PlanCursor
              layout={layout}
              cx={active.x}
              visible={hoveredIdx !== null}
              solarKw={active.solarKw}
              loadKw={active.loadKw}
              socPct={active.socPct}
            />
            <rect
              x={layout.m.l}
              y={layout.m.t}
              width={layout.iw}
              height={layout.batteryBottom - layout.m.t}
              fill="transparent"
              tabIndex={0}
              role="slider"
              aria-label="Inspect hour of the day"
              aria-valuemin={0}
              aria-valuemax={stops.length - 1}
              aria-valuenow={activeIdx}
              aria-valuetext={`${active.kind} ${active.time}, solar ${active.solarKw.toFixed(active.decimals)} kilowatts, home load ${active.loadKw.toFixed(active.decimals)} kilowatts, battery ${active.socPct === null ? 'unavailable' : `${Math.round(active.socPct)} percent`}`}
              onPointerMove={(event) => show(indexAt(event))}
              onPointerDown={(event) => show(indexAt(event))}
              onPointerLeave={hide}
              onBlur={hide}
              onKeyDown={onKeyDown}
            />
          </svg>
        )}
        <ChartTooltip tip={tip} containerWidth={width} />
      </div>
      <p className="readout" id={readoutId} aria-live="off">
        <b>{readout[0]}</b>
        {readout[1]}
        <b>{readout[2]}</b>
        {readout[3]}
        <b>{readout[4]}</b>
        {readout[5]}
        <b>{readout[6]}</b>
        {readout[7]}
        <b>{readout[8]}</b>
      </p>
    </>
  );
}

interface CursorProps {
  layout: ReturnType<typeof planLayout>;
  cx: number;
  visible: boolean;
  solarKw: number;
  loadKw: number;
  socPct: number | null;
}

/** Vertical guide plus one dot per series at the inspected timestamp. */
function PlanCursor({ layout, cx, visible, solarKw, loadKw, socPct }: CursorProps) {
  const opacity = visible ? 1 : 0;
  return (
    <>
      <line
        x1={cx}
        x2={cx}
        y1={layout.m.t}
        y2={layout.batteryBottom}
        stroke="var(--primary)"
        strokeWidth="1.5"
        opacity={opacity}
      />
      <circle
        cx={cx}
        cy={layout.ySolar(solarKw)}
        r="4"
        fill="#fff"
        stroke="var(--c-solar)"
        strokeWidth="2"
        opacity={opacity}
      />
      <circle
        cx={cx}
        cy={layout.ySolar(loadKw)}
        r="4"
        fill="#fff"
        stroke="var(--text)"
        strokeWidth="2"
        opacity={opacity}
      />
      {socPct !== null && (
        <circle
          cx={cx}
          cy={layout.yBattery(socPct)}
          r="4"
          fill="#fff"
          stroke="var(--primary)"
          strokeWidth="2"
          opacity={opacity}
        />
      )}
    </>
  );
}
